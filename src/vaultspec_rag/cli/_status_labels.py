"""Pure label and duration formatting for the ``server status`` renderer.

Deterministic string producers extracted from ``_status_render``: they map raw
health/jobs signals to the operator-facing words (identity, network, model,
busy/queue/jobs) and format durations and timestamps. No console I/O and no
service probing - the renderer computes the signals and these turn them into
text, which keeps the render module focused on orchestration.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple, cast

import pydantic

from .._job_errors import JobErrorKind
from .._job_values import count, mapping, measurement, text
from .._operator_commands import (
    IndexCommandOptions,
    index_command,
    server_jobs_command,
    server_restart_remedy,
    server_status_command,
    server_stop_command,
    server_updates_prune_command,
)
from .._source_types import PublicSourceType
from .._timestamps import parse_iso_timestamp
from ..operator_state._features import TypesafeState
from ..operator_state._models import ServiceFeatures
from ..operator_state._service import DegradationReason, HealthVerdict
from ._cli_format import NOT_REPORTED, _counted_unit, _duration_phrase


def health_typesafe(health: dict[str, object] | None) -> object:
    """Return the Typesafe snapshot a service's health reports, if any."""
    return health_section(health, "features").get("typesafe")


def typesafe_label(snapshot: object) -> str:
    """Render daemon evidence only; caller credentials are not service state."""
    report = mapping(snapshot)
    try:
        state = TypesafeState(str(report.get("state")))
    except ValueError:
        return NOT_REPORTED
    if state is TypesafeState.PENDING:
        if report.get("recovery_pending") is True:
            return "on (retry available after errors, awaiting a successful evaluation)"
        if measurement(report.get("last_success_age_seconds")) is not None:
            return "on (previously evaluated successfully, no recent success)"
    return state.label


if TYPE_CHECKING:
    from collections.abc import Callable

    from ..config._types import PreprocessMode

__all__ = [
    "DOMAIN_INDEX_FAMILY",
    "DegradedFinding",
    "_failed_job_total",
    "_failing_project_label",
    "_format_started_label",
    "_format_status_duration",
    "_get_token_label",
    "_held_by_borrower",
    "_model_ready_label",
    "_network_label",
    "_plain_status_label",
    "_process_identity_label",
    "_status_busy_label",
    "_status_env_label",
    "_status_health_label",
    "_status_is_held",
    "_status_jobs_label",
    "_status_queue_label",
    "_status_uptime_label",
    "degradation_findings",
    "degradation_lines",
    "render_degradation",
]


def _get_token_label(token_match: bool | None) -> str:
    if token_match is None:
        return "not verified by this status check"
    if token_match:
        return "verified"
    return "does not match the recorded service"


def _model_ready_label(value: object) -> str:
    if value is True:
        return "ready"
    if value is False:
        return "not ready"
    return NOT_REPORTED


def service_features(health: dict[str, object] | None) -> ServiceFeatures | None:
    """Parse the feature section a service's health reports, or ``None``.

    A section this build cannot read - an older daemon, or none at all - is
    not a set of features to render.
    """
    try:
        return ServiceFeatures.model_validate(health_section(health, "features"))
    except pydantic.ValidationError:
        return None


_PREPROCESS_MODE_LABELS: dict[PreprocessMode, str] = {
    "default": "on (hooks run for projects that configure them)",
    "off": "off (VAULTSPEC_RAG_PREPROCESS=off; no project's hooks run)",
}


def preprocess_mode_label(features: ServiceFeatures | None) -> str:
    """Say whether the service runs projects' preprocessing hooks."""
    if features is None:
        return NOT_REPORTED
    return _PREPROCESS_MODE_LABELS[features.preprocess_mode]


def watcher_enabled_label(features: ServiceFeatures | None) -> str:
    """Say whether the service follows file changes at all."""
    if features is None:
        return NOT_REPORTED
    if features.watcher_enabled:
        return "on (indexes follow file changes)"
    return "off (indexes change only when you run index)"


def reranker_label(features: ServiceFeatures | None) -> str:
    """Say whether reranking is off by choice, ready, or not yet loaded."""
    if features is None:
        return NOT_REPORTED
    if not features.reranker_enabled:
        return "off (disabled in configuration)"
    return "ready" if features.reranker_loaded else "not loaded yet"


def _process_identity_label(pid_alive: bool, pid_is_ours: bool) -> str:
    if pid_is_ours:
        return "verified"
    if pid_alive:
        return "does not match the recorded service"
    return "not verified because the process is not running"


def _network_label(port_listening: bool) -> str:
    """Say whether the port is answering, and nothing else.

    It used to take ``pid_alive`` and branch on it to the same string the
    fallback already returned, so the argument could not change the answer.
    Whether the process is up is its own line on the status surface, one row
    above this one, which is where an operator reads it.
    """
    return "accepting connections" if port_listening else "not accepting connections"


def _plain_status_label(state: str) -> str:
    return re.sub(r"\[[^]]*\]", "", state)


def _format_status_duration(raw: object) -> str:
    if not isinstance(raw, int | float):
        return NOT_REPORTED
    return _duration_phrase(max(0, int(float(raw))), days=True)


def _format_started_label(raw: object) -> str:
    if not isinstance(raw, str) or not raw or raw == "unknown":
        return "not reported by local record"
    started = parse_iso_timestamp(raw, field="started_at")
    if started is None:
        return raw
    return f"{started.astimezone().strftime('%H:%M:%S')} local time"


def _status_health_label(
    health: dict[str, object] | None,
    *,
    port_listening: bool,
) -> str:
    if isinstance(health, dict):
        raw_status = health.get("status")
        if not isinstance(raw_status, str) or not raw_status or raw_status == "unknown":
            return NOT_REPORTED
        status = raw_status
        if status == "ready":
            return "ready for requests"
        if status == "starting":
            return "starting up"
        if status == "paused":
            return _held_requests_label(health)
        return status.replace("_", " ")
    return "not reachable" if port_listening else "not available"


def _held_requests_label(health: dict[str, object]) -> str:
    """Describe a deliberate hold, and say whose it is to release.

    Ownership is the part an operator acts on: their own pause ends when they
    resume it, and a borrower's does not end on any command they can run. The
    witness says a hold is owned without saying by whom, which is exactly enough
    to choose between those two sentences.
    """
    match health.get("quiesce"):
        case {"borrower_bound": True}:
            return "paused for a GPU borrower; not resumable until it finishes"
        case _:
            return "paused; not serving requests"


def _held_by_borrower(health: dict[str, object] | None) -> bool:
    """Return whether a reported hold is owned by a GPU borrower."""
    if not isinstance(health, dict):
        return False
    match health.get("quiesce"):
        case {"borrower_bound": bool() as bound}:
            return bound
        case _:
            return False


def _status_is_held(health: dict[str, object] | None) -> bool:
    """Return whether the service reports itself deliberately held."""
    return isinstance(health, dict) and health.get("status") == "paused"


class _JobCounts(NamedTuple):
    """The counts every busy, queue, and processed row is read from.

    ``working`` and ``waiting`` are the service's own split of ``running``;
    nothing here subtracts one count from another.
    """

    running: int
    working: int
    waiting: int


def _job_counts(jobs: dict[str, object] | None) -> _JobCounts | None:
    """Read the job counts once for every row that reports on them.

    ``None`` means the service reported no jobs at all, or reported running
    jobs without saying which of them work and which wait. Each caller renders
    that as an absence rather than as an idle service - the distinction the
    availability flag exists to carry - because the split is the service's to
    state and is never worked out from the other counts.
    """
    if not isinstance(jobs, dict) or jobs.get("available") is not True:
        return None
    running = count(jobs.get("running")) or 0
    working = count(jobs.get("working"))
    waiting = count(jobs.get("waiting"))
    if running > 0 and working is None and waiting is None:
        return None
    return _JobCounts(
        running=running,
        working=working or 0,
        waiting=waiting or 0,
    )


def _held_job_total(jobs: dict[str, object] | None) -> int:
    """Count the jobs a hold is keeping from running."""
    count = _job_phase_counts(jobs).get("paused")
    return count if isinstance(count, int) else 0


def _status_busy_label(jobs: dict[str, object] | None) -> str:
    counts = _job_counts(jobs)
    if counts is None:
        return NOT_REPORTED
    if counts.running <= 0:
        # Work stopped by a pause is not work the service does not have. Held
        # jobs are neither working nor waiting, so reading only those counts
        # rendered a service holding real work as "idle".
        held = _held_job_total(jobs)
        if held > 0:
            return f"{_counted_unit(held, 'job')} held by the pause"
        return "idle"
    # Nothing working while jobs are running means every one of them waits, which
    # is not work in progress.
    if counts.working <= 0:
        return f"{_counted_unit(counts.waiting, 'job')} waiting"
    processing = f"processing {_counted_unit(counts.working, 'job')}"
    if counts.waiting > 0:
        return f"{processing}; {counts.waiting} waiting"
    return processing


def _status_queue_label(jobs: dict[str, object] | None) -> str:
    counts = _job_counts(jobs)
    if counts is None:
        return NOT_REPORTED
    if counts.running <= 0:
        return "nothing waiting"
    if counts.waiting > 0:
        return (
            f"{_counted_unit(counts.waiting, 'waiting job')}; "
            f"{_counted_unit(counts.working, 'active job')}"
        )
    return f"nothing waiting; {_counted_unit(counts.working, 'active job')}"


def _job_phase_counts(jobs: dict[str, object] | None) -> dict[str, object]:
    if not isinstance(jobs, dict) or jobs.get("available") is not True:
        return {}
    phases = jobs.get("phases")
    return cast("dict[str, object]", phases) if isinstance(phases, dict) else {}


def _failed_job_total(jobs: dict[str, object] | None) -> int:
    """Count the failed jobs the service reported, across both phase names."""
    phases = _job_phase_counts(jobs)
    total = 0
    for key in ("error", "failed"):
        count = phases.get(key)
        if isinstance(count, int):
            total += count
    return total


def _status_jobs_label(jobs: dict[str, object] | None) -> str:
    counts = _job_counts(jobs)
    if counts is None:
        return NOT_REPORTED
    done = _job_phase_counts(jobs).get("done")
    finished_count = done if isinstance(done, int) else 0
    return (
        f"{finished_count} finished, {counts.working} active, "
        f"{counts.waiting} waiting, {_failed_job_total(jobs)} failed"
    )


def _status_uptime_label(health: dict[str, object] | None) -> str:
    if not isinstance(health, dict):
        return NOT_REPORTED
    return _format_status_duration(health.get("uptime_s"))


@dataclass(frozen=True)
class DegradedFinding:
    """One reported cause of degradation plus the verb that inspects it.

    ``cause`` is what the operator is told is wrong, ``detail`` narrows it to a
    specific job or subsystem, and ``command`` is a runnable next move. Only
    ``cause`` is guaranteed: a cause nothing could be paired with is still
    reported, because an unexplained problem the operator can see beats a
    problem silently dropped for want of a remedy.
    """

    cause: str
    detail: str = ""
    command: str = ""
    family: str = ""

    def as_dict(self, *, port_arg: str = "") -> dict[str, str]:
        payload = {"cause": self.cause}
        if self.detail:
            payload["detail"] = self.detail
        if self.command:
            payload["command"] = f"{self.command}{port_arg}"
        if self.family:
            payload["family"] = self.family
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> DegradedFinding:
        """Rebuild a finding a caller carried through a JSON envelope."""
        return cls(
            cause=text(payload.get("cause")),
            detail=text(payload.get("detail")),
            command=text(payload.get("command")),
            family=text(payload.get("family")),
        )


#: The family of a per-domain index degradation, which the index status
#: reports as a structured record rather than a service degradation code.
DOMAIN_INDEX_FAMILY = "domain_index"

#: Families whose signal records something that HAPPENED, not something that
#: IS. Such a signal explains a reason the service reported, but is never
#: promoted to a cause on its own: the service alone decides whether a past
#: failure still bears on the running process, and it bounds that judgement to
#: the current generation. A renderer that promoted the signal anyway would
#: restate a verdict the service deliberately withheld - listing a failure from
#: a previous generation under "degraded because", which is the defect the
#: generation bound exists to prevent. Every other family reports live state,
#: so an unclaimed one is still worth surfacing.
_HISTORICAL_FAMILIES = frozenset({DegradationReason.JOB_FAILED})


def health_section(health: dict[str, object] | None, key: str) -> dict[str, object]:
    """Return ``health[key]`` when it is a dict, else an empty one.

    Every caller then does ``.get(...)`` on the result, so returning ``{}``
    rather than ``None`` for an absent or malformed section is what keeps the
    readers free of a second layer of isinstance checks. The jobs and qdrant
    sections had a copy of this each, differing only in the key.
    """
    if not isinstance(health, dict):
        return {}
    section = health.get(key)
    return cast("dict[str, object]", section) if isinstance(section, dict) else {}


def _failing_entries(health: dict[str, object] | None) -> list[dict[str, object]]:
    """Return the failing project indexes the service named, in its order.

    The service folds job history per project and source, bounds the list,
    and orders it degrading first, newest first. An entry this build cannot
    address by job id is dropped rather than rendered without a remedy.
    """
    entries = mapping(health_section(health, "jobs").get("failing")).get("entries")
    if not isinstance(entries, list):
        return []
    return [
        entry
        for entry in (mapping(item) for item in cast("list[object]", entries))
        if text(entry.get("id")).strip()
    ]


def _short_job_id(job_id: str) -> str:
    """Shorten a long job id for prose; commands always carry the full id."""
    return job_id[:8] if len(job_id) > 12 else job_id


def _job_age_label(finished_at: object, *, now: float) -> str:
    if not isinstance(finished_at, int | float):
        return ""
    elapsed = now - float(finished_at)
    # A negative age means the clocks disagree, not that the job finishes in the
    # future. Saying nothing is better than an age no operator can act on.
    if elapsed < 0:
        return ""
    return f", {_format_status_duration(elapsed)} ago"


def _failed_job_identity(
    record: dict[str, object],
    *,
    now: float,
    with_kind: bool,
) -> str:
    """Name the failed job and how long ago it finished.

    ``with_kind`` is false wherever the error kind is already carried by the
    cause line above this one, so the same word never appears twice.
    """
    job_id = record.get("id")
    if not isinstance(job_id, str) or not job_id.strip():
        return ""
    kind = text(record.get("error_kind"))
    kind_text = f" ({kind})" if with_kind and kind else ""
    age = _job_age_label(record.get("finished_at"), now=now)
    return f"job {_short_job_id(job_id.strip())}{kind_text}{age}"


def _failing_project_label(
    health: dict[str, object] | None,
    *,
    now: float | None = None,
) -> str:
    """Describe the first failing project index listed, or return ``""``.

    The entry may no longer degrade health; it is still the operator's
    newest unresolved failure, so it is named either way.
    """
    entries = _failing_entries(health)
    if not entries:
        return ""
    observed_at = time.time() if now is None else now
    record = entries[0]
    identity = _failed_job_identity(record, now=observed_at, with_kind=True)
    project_root = text(record.get("project_root"))
    return f"{identity} in {project_root}" if project_root else identity


def _failed_job_finding(
    health: dict[str, object] | None,
    now: float,
) -> DegradedFinding | None:
    """Name the first failing project index that degrades health.

    Only a degrading entry explains a ``job_failed`` verdict. A listed entry
    past the degradation window is history and is named by the failure
    follow-up instead.
    """
    degrading = [
        entry for entry in _failing_entries(health) if entry.get("degrading") is True
    ]
    if not degrading:
        return None
    record = degrading[0]
    job_id = text(record.get("id")).strip()
    kind = text(record.get("error_kind"))
    # The service serves every project, so a rebuild is named only with the
    # project it belongs to; run anywhere else it would rebuild the wrong one.
    project_root = record.get("project_root")
    rebuild = (
        _rebuild_remedy(record, project_root=project_root)
        if isinstance(project_root, str) and project_root
        else ""
    )
    reported = count(
        mapping(health_section(health, "jobs").get("failing")).get("degrading")
    )
    more = (reported or len(degrading)) - 1
    identity = _failed_job_identity(record, now=now, with_kind=False)
    where = (
        f" in {project_root}" if isinstance(project_root, str) and project_root else ""
    )
    return DegradedFinding(
        cause=f"a project's index run failed{f': {kind}' if kind else ''}",
        detail=f"{identity}{where}" + (f"; {more} more failing" if more > 0 else ""),
        command=rebuild or f"vaultspec-rag server logs --job-id {job_id}",
        family=DegradationReason.JOB_FAILED,
    )


def _stalled_jobs_finding(
    health: dict[str, object] | None,
    now: float,
) -> DegradedFinding | None:
    _ = now
    stalled = health_section(health, "jobs").get("stalled")
    if not isinstance(stalled, int) or stalled <= 0:
        return None
    return DegradedFinding(
        cause=f"{_counted_unit(stalled, 'indexing job')} stopped reporting progress",
        command=server_jobs_command(),
        family=DegradationReason.JOBS_STALLED,
    )


def _undispatched_jobs_finding(
    health: dict[str, object] | None,
    now: float,
) -> DegradedFinding | None:
    _ = now
    undispatched = health_section(health, "jobs").get("undispatched")
    if not isinstance(undispatched, int) or undispatched <= 0:
        return None
    return DegradedFinding(
        cause=(
            f"nothing is starting {_counted_unit(undispatched, 'queued indexing job')}"
        ),
        detail="the service dispatches queued work again when it restarts",
        # Queued work has no state filter of its own; the unfiltered view
        # lists it directly after running work.
        command=server_jobs_command(state=None),
        family=DegradationReason.JOBS_UNDISPATCHED,
    )


def _vector_service_finding(
    health: dict[str, object] | None,
    now: float,
) -> DegradedFinding | None:
    _ = now
    section = health_section(health, "qdrant")
    if section.get("alive") is not False:
        return None
    # The service restarts a dead server once on its own; a server still
    # reported dead needs a new service, so the remedy is both commands and
    # the first of them is the one offered to run.
    refusal = str(section.get("restart_refusal") or "")
    return DegradedFinding(
        cause="the vector storage service is not live",
        detail=(
            (f"its restart started nothing: {refusal}; " if refusal else "")
            + server_restart_remedy()
        ),
        command=server_stop_command(),
        family=DegradationReason.VECTOR_SERVICE_UNAVAILABLE,
    )


def _models_finding(
    health: dict[str, object] | None,
    now: float,
) -> DegradedFinding | None:
    _ = now
    if not isinstance(health, dict) or health.get("models_loaded") is not False:
        return None
    return DegradedFinding(
        cause="the embedding models are not loaded",
        detail="run server warmup when the model files are missing",
        command="vaultspec-rag server doctor",
        family=DegradationReason.MODELS_NOT_LOADED,
    )


def _conformance_finding(
    health: dict[str, object] | None,
    now: float,
) -> DegradedFinding | None:
    _ = now
    if not isinstance(health, dict):
        return None
    nonconforming = health.get("nonconforming")
    if not isinstance(nonconforming, list) or not nonconforming:
        return None
    return DegradedFinding(
        cause="indexed collections were built by a different embedding model",
        detail=(
            "their vectors cannot be ranked against queries from the current "
            "model; rebuild the affected index to restore ranking"
        ),
        command=index_command(
            PublicSourceType.COMBINED, IndexCommandOptions(rebuild=True)
        ),
        family=DegradationReason.NONCONFORMING,
    )


def _quarantine_finding(
    health: dict[str, object] | None,
    now: float,
) -> DegradedFinding | None:
    _ = now
    entries = health_section(health, "qdrant").get("quarantined")
    if not isinstance(entries, list) or not entries:
        return None
    return DegradedFinding(
        cause="collections are quarantined out of the vector store",
        detail=(
            "they failed to load and were moved aside, so the roots that own "
            "them answer with incomplete results until they are re-indexed; "
            "nothing was deleted"
        ),
        command="vaultspec-rag server qdrant quarantine",
        family=DegradationReason.QUARANTINED,
    )


def _store_format_finding(
    health: dict[str, object] | None,
    now: float,
) -> DegradedFinding | None:
    _ = now
    migrated_from = health_section(health, "qdrant").get("migrated_from")
    if not isinstance(migrated_from, str) or not migrated_from:
        return None
    return DegradedFinding(
        cause="the vector store was carried across a server version change",
        detail=(
            f"it was written by Qdrant {migrated_from} and has been migrated "
            "forward by the version now running; the migration is irreversible, "
            "so keep a copy before attempting to go back to the older binary"
        ),
        command=server_status_command(),
        family=DegradationReason.STORE_CARRIED_ACROSS,
    )


def _stale_watcher_roots_finding(
    health: dict[str, object] | None,
    now: float,
) -> DegradedFinding | None:
    _ = now
    reported = _reported_degradations(health) if isinstance(health, dict) else []
    if not any(
        isinstance(entry, dict)
        and cast("dict[str, object]", entry).get("reason")
        == DegradationReason.STALE_WATCHER_ROOTS
        for entry in reported
    ):
        return None
    return DegradedFinding(
        cause="watched project roots no longer exist",
        detail=(
            "their automatic updates were stopped; pruning forgets them and "
            "touches no index data"
        ),
        command=server_updates_prune_command(),
        family=DegradationReason.STALE_WATCHER_ROOTS,
    )


#: The structured signal that proves each degradation code and names the verb
#: that inspects it. The service states WHAT is wrong as a code; the payload's
#: structured sections say WHERE to look, so a reworded detail never costs the
#: remediation. ``JOBS_DEGRADED`` has no inspecting signal of its own and is
#: rendered from its detail alone.
_EVIDENCE: dict[
    DegradationReason,
    Callable[[dict[str, object] | None, float], DegradedFinding | None],
] = {
    DegradationReason.JOBS_STALLED: _stalled_jobs_finding,
    DegradationReason.JOBS_UNDISPATCHED: _undispatched_jobs_finding,
    DegradationReason.JOB_FAILED: _failed_job_finding,
    DegradationReason.QUARANTINED: _quarantine_finding,
    DegradationReason.STORE_CARRIED_ACROSS: _store_format_finding,
    DegradationReason.VECTOR_SERVICE_UNAVAILABLE: _vector_service_finding,
    DegradationReason.NONCONFORMING: _conformance_finding,
    DegradationReason.MODELS_NOT_LOADED: _models_finding,
    DegradationReason.STALE_WATCHER_ROOTS: _stale_watcher_roots_finding,
}


def _reported_degradations(payload: dict[str, object]) -> list[object]:
    """Return a payload's reported degradation entries, whichever kind it carries.

    A service health payload carries coded ``degradations``; an index status
    payload carries structured per-domain ``degraded_reasons`` records.
    """
    reasons = payload.get("degradations", payload.get("degraded_reasons"))
    return cast("list[object]", reasons) if isinstance(reasons, list) else []


def _health_is_degraded(payload: dict[str, object]) -> bool:
    """Whether a health verdict owes the operator a reason.

    Anything but ``ready`` - including a verdict this build has never seen -
    is treated as a service with something to explain.
    """
    status = payload.get("status")
    return isinstance(status, str) and status != HealthVerdict.READY


#: Operator vocabulary for a per-domain index degradation: the phrasing and the
#: inspecting verb for each stable reason token the job registry records. A
#: token with no entry is still rendered, quoted verbatim inside the phrase, and
#: falls back to the log filter for the named job.
_DOMAIN_REASONS = {
    "stalled": ("is stalled", server_jobs_command()),
    "failed": ("failed", ""),
    "interrupted": ("was interrupted", ""),
}


def _domain_cause(record: dict[str, object]) -> str:
    """Compose the cause sentence for a structured per-domain record.

    A record this build cannot phrase is flattened to its own fields, never
    rendered as a container: a repr in front of an operator is the defect this
    renderer exists to remove.
    """
    reason = record.get("reason")
    if not isinstance(reason, str) or not reason:
        return ", ".join(f"{key}: {value}" for key, value in record.items() if value)
    source = record.get("source")
    domain = (
        f"the {source} index job"
        if isinstance(source, str) and source
        else "an index job"
    )
    phrase, _ = _DOMAIN_REASONS.get(reason, (f"reported {reason}", ""))
    kind = text(record.get("error_kind"))
    return f"{domain} {phrase}{f': {kind}' if kind else ''}"


#: Sources a single index rebuild addresses; ``combined`` is a selection
#: across them, never the source of one job.
_REBUILDABLE_SOURCES = frozenset(
    {PublicSourceType.VAULT, PublicSourceType.CODE, PublicSourceType.DOCUMENT}
)


def _rebuild_remedy(
    record: dict[str, object], *, project_root: str | None = None
) -> str:
    """The rebuild a failed job's refusal asks for, or an empty string.

    A job refused as ``full_reindex_required`` names its remedy: its own logs
    only restate the refusal, and no command but the rebuild of its source
    clears it. *project_root* names the project in the command, for a caller
    that is not already scoped to it.
    """
    source = record.get("source")
    if (
        text(record.get("error_kind")) == JobErrorKind.FULL_REINDEX_REQUIRED.value
        and isinstance(source, str)
        and source in _REBUILDABLE_SOURCES
    ):
        return index_command(
            source, IndexCommandOptions(rebuild=True, target=project_root)
        )
    return ""


def _domain_degradation(record: dict[str, object]) -> DegradedFinding:
    """Turn one structured per-domain index degradation into a finding."""
    raw_job_id = record.get("job_id")
    job_id = raw_job_id.strip() if isinstance(raw_job_id, str) else ""
    _, command = _DOMAIN_REASONS.get(str(record.get("reason")), ("", ""))
    command = _rebuild_remedy(record) or command
    if not command and job_id:
        command = f"vaultspec-rag server logs --job-id {job_id}"
    return DegradedFinding(
        cause=_domain_cause(record),
        detail=f"job {_short_job_id(job_id)}" if job_id else "",
        command=command,
        family=DOMAIN_INDEX_FAMILY,
    )


def degradation_findings(
    payload: dict[str, object] | None,
    *,
    now: float | None = None,
) -> list[DegradedFinding]:
    """Pair every reported degradation cause with the verb that inspects it.

    This is the one place that turns a degradation report into operator-facing
    causes and remedies - extend it rather than adding a second renderer. It
    accepts the service health payload, whose ``degradations`` are codes backed
    by structured signals in the same payload, and the index status payload,
    whose ``degraded_reasons`` are structured per-domain records.

    The reported entries are the authority on what is wrong, so each is rendered
    whether or not it can be paired. The structured signals are the authority on
    where to look, so the remediation is derived from them by code, and a
    proven current-state signal no entry claimed is reported anyway.

    A service that reports no problem gets no findings even when a failed job
    sits in its history: history is reported elsewhere and is not a verdict on
    the running process.
    """
    if not isinstance(payload, dict):
        return []
    reported = _reported_degradations(payload)
    if not reported and not _health_is_degraded(payload):
        return []
    unclaimed = _proven_findings(payload, time.time() if now is None else now)
    findings = [_reported_finding(entry, unclaimed) for entry in reported]
    # A reason that paired with no signal means the service named a cause this
    # renderer cannot inspect, and a historical signal may be precisely its
    # explanation - so it is surfaced. When every reason found
    # its signal, a leftover historical one explains nothing that was reported
    # and promoting it would invent a cause the service did not claim.
    unexplained = any(not finding.family for finding in findings)
    findings.extend(
        finding
        for finding in unclaimed.values()
        if unexplained or finding.family not in _HISTORICAL_FAMILIES
    )
    return [finding for finding in findings if finding.cause]


def _reported_finding(
    entry: object,
    unclaimed: dict[DegradationReason, DegradedFinding],
) -> DegradedFinding:
    """Render one reported entry, claiming the signal that explains it.

    A code this build does not know - a newer service's - is rendered from its
    detail verbatim rather than dropped, because it is still the one message
    explaining the degradation.
    """
    if not isinstance(entry, dict):
        return DegradedFinding(cause=str(entry).strip())
    record = cast("dict[str, object]", entry)
    if "source" in record:
        return _domain_degradation(record)
    cause = str(record.get("detail") or "").strip()
    try:
        code = DegradationReason(str(record.get("reason")))
    except ValueError:
        return DegradedFinding(cause=cause)
    evidence = unclaimed.pop(code, None)
    if evidence is None:
        return DegradedFinding(cause=cause or code.label)
    return DegradedFinding(
        cause=cause or code.label,
        detail=evidence.detail,
        command=evidence.command,
        family=evidence.family,
    )


def _proven_findings(
    payload: dict[str, object],
    now: float,
) -> dict[DegradationReason, DegradedFinding]:
    """Build the finding for every code whose structured signal fires."""
    return {
        code: finding
        for code, builder in _EVIDENCE.items()
        if (finding := builder(payload, now)) is not None
    }


def degradation_lines(
    findings: list[DegradedFinding],
    *,
    header: str,
    remediation: bool = True,
    port_arg: str = "",
) -> list[str]:
    """Shape findings into operator lines under ``header``.

    With ``remediation`` each cause is followed by its indented detail and the
    command that inspects it. Without it only the causes are listed, which is
    the compact shape for a surface that already states its own next action.
    """
    if not findings:
        return []
    lines = [header]
    for finding in findings:
        lines.append(f"  - {finding.cause}")
        if not remediation:
            continue
        if finding.detail:
            lines.append(f"    {finding.detail}")
        if finding.command:
            lines.append(f"    {finding.command}{port_arg}")
    return lines


def render_degradation(
    payload: dict[str, object] | None,
    *,
    header: str,
    remediation: bool = True,
    port_arg: str = "",
    now: float | None = None,
) -> list[str]:
    """Render a payload's degradation report as operator lines.

    The single entry point for any surface that shows why something is
    degraded. A caller that also needs the findings themselves - to choose a
    next action, or to put them in a JSON envelope - composes
    :func:`degradation_findings` with :func:`degradation_lines` instead of
    re-deriving either half.
    """
    return degradation_lines(
        degradation_findings(payload, now=now),
        header=header,
        remediation=remediation,
        port_arg=port_arg,
    )


def _status_env_label(health: dict[str, object] | None) -> str:
    """Return the daemon's python interpreter from /health, or a clear miss.

    The service runs in whatever interpreter launched ``server start`` (it does
    not provision its own python), so surfacing it makes the service<->env
    coupling visible at a glance.
    """
    if isinstance(health, dict):
        exe = health.get("executable")
        if isinstance(exe, str) and exe:
            return exe
    return NOT_REPORTED
