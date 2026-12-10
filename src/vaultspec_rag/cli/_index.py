"""``index`` and ``clean`` commands: build or delete index data."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, NamedTuple, cast

if TYPE_CHECKING:
    import pathlib
    from contextlib import AbstractContextManager
    from types import ModuleType

    from .._public_index import DocumentScanResult
    from ..api import AllIndexOutcomes
    from ..indexer import IndexResult
    from ..indexer._content_discovery import (
        AdmissionCount,
        AdmissionSample,
        ContentScanResult,
    )
    from ..progress import ProgressReporter

import typer

import vaultspec_rag.cli as _cli

from .._job_errors import JobError, remediation
from .._operator_commands import (
    IndexCommandOptions,
    index_command,
    index_source_option,
    server_status_command,
)
from .._source_types import (
    INDEX_SOURCES,
    PublicSourceType,
    SourceTypeParseError,
    parse_source_type,
)
from .._store_locks import VaultStoreLockedError
from .._store_writes import InsufficientDiskSpaceError
from ..config._types import EnvVar
from ..indexer._run_ledger_models import RunAuthority
from ..job_models import FIRST_BUILD_OPERATION, JobMode
from ..registry import get_registry
from ..serviceclient._compat import resolve_data_plane_service
from ..serviceclient._transport import _try_http_index_audit, _try_http_reindex
from ._app import (
    JSON_OPTION_HELP,
    CLIState,
    JsonMode,
    PortOption,
    app,
)
from ._cli_format import _counted_unit
from ._core import logger
from ._gpu_errors import _handle_gpu_error
from ._gpu_lease import BorrowGPUError, run_with_borrowed_gpu
from ._render import (
    COMMAND,
    _display_port_unreachable_error,
    _display_service_error,
    _display_service_version_error,
    _emit_json,
    _emit_json_error_and_exit,
    _format_local_index_busy_message,
    _plain,
    _styled,
    exit_with_error,
)
from ._search import _suppress_hf_progress


def _warn_preprocess_flag_ignored_when_delegating(json_mode: bool) -> None:
    """Warn loudly that --no-preprocess does not apply to a delegated run.

    The flag only shapes an in-process run: when the CLI delegates to a
    running service, that service preprocesses under the mode it was started
    with and cannot be overridden per request. The run still proceeds, so this
    warns loudly rather than silently accepting a flag it cannot honour.
    Emitted through the logger (so it survives ``--json`` on stderr) and,
    in human mode, printed as a visible ``Warning:`` line.
    """
    message = (
        "--no-preprocess does not apply to a delegated index run: the running "
        "service preprocesses under the mode it was started with, and this run "
        "uses that mode. Start the service with --no-preprocess to change it."
    )
    logger.warning("%s", message)
    if not json_mode:
        _plain(f"Warning: {message}")


def _apply_preprocess_off_env() -> None:
    """Set the preprocess kill-switch env for the in-process run about to begin.

    The ``preprocess_mode`` config property reads the env var live, so setting
    it here (before indexing) takes effect without a config rebuild.
    """
    os.environ[EnvVar.PREPROCESS.value] = "off"


def _index_route_label(via: str) -> str:
    if via == "service":
        return "running service"
    if via == "in-process":
        return "this command"
    return via.replace("-", " ")


def _index_source_label(source: str) -> str:
    if source == "code":
        return "Source code"
    if source == "vault":
        return "Vault"
    if source == "document":
        return "Documents"
    if source == "not_reported":
        return "Index source not reported"
    return source.replace("_", " ").capitalize()


def _parse_index_source(
    value: object,
    *,
    command: str,
    json_mode: bool,
) -> PublicSourceType:
    """Parse a CLI source selection, honouring the legacy spellings.

    One vocabulary for the flag, whatever the verb does with it. Accepting
    ``docs`` to index and refusing it to verify would be a split an operator
    has no way to predict from the help, and it refused ``all`` - the flag's
    own default - along with it, leaving no spelling that verified every
    source. What exact verification actually requires is that the scope be
    named rather than defaulted, and that is enforced on its own.
    """
    try:
        return parse_source_type(value, allow_aliases=True)
    except SourceTypeParseError as exc:
        if json_mode:
            _emit_json_error_and_exit(
                command,
                exc.error_kind,
                str(exc),
                2,
                **exc.as_payload(),
            )
        _plain(f"Error: {exc}")
        raise typer.Exit(code=2) from None


def _format_index_duration(raw: object) -> str:
    milliseconds = _duration_milliseconds(raw)
    if milliseconds is None:
        return "not reported"
    if milliseconds < 1000:
        return _counted_unit(milliseconds, "millisecond")
    seconds = milliseconds / 1000.0
    if seconds < 10:
        return (
            _counted_unit(int(seconds), "second")
            if seconds.is_integer()
            else f"{seconds:.1f} seconds"
        )
    return _counted_unit(round(seconds), "second")


def _duration_milliseconds(raw: object) -> int | None:
    """Normalize an optional daemon duration into a non-negative whole value."""
    if isinstance(raw, int | float):
        raw_milliseconds = float(raw)
    elif isinstance(raw, str):
        try:
            raw_milliseconds = float(raw)
        except ValueError:
            return None
    else:
        return None
    try:
        return max(0, int(raw_milliseconds))
    except (OverflowError, ValueError):
        return None


def _print_index_summary(sources: list[dict[str, object]], *, via: str) -> None:
    _plain(f"Indexing summary: ran in {_index_route_label(via)}.")
    if not sources:
        _cli.console.print("No sources indexed.")
        return
    for row in sources:
        source = str(row.get("source") or "not_reported")
        label = _index_source_label(source)
        duration = _format_index_duration(row.get("duration_ms"))
        duration_text = (
            f"finished in {duration}"
            if duration != "not reported"
            else "duration not reported"
        )
        # An index of a source that was never built is its first build, not
        # an update of one, and the counts below read very differently once
        # the reader knows which they are looking at.
        if row.get("effective_mode") == FIRST_BUILD_OPERATION:
            label = f"{label} (first build)"
        _plain(
            f"{label}: added {row.get('added', 0)}; "
            f"updated {row.get('updated', 0)}; "
            f"removed {row.get('removed', 0)}; "
            f"total {row.get('total', 0)}; "
            f"{duration_text}",
            soft_wrap=True,
        )


class _DryRunScan(NamedTuple):
    """Source discovery and display samples for a dry run."""

    code_scan: ContentScanResult | None
    document_scan: DocumentScanResult | None
    code_files: list[str]
    document_files: list[str]
    vault_count: int
    vault_files: list[str]

    @property
    def files(self) -> list[str]:
        return [*self.code_files, *self.document_files, *self.vault_files]

    @property
    def total(self) -> int:
        document_total = self.document_scan.total_files if self.document_scan else 0
        return len(self.code_files) + document_total + self.vault_count

    @property
    def truncated(self) -> bool:
        return self.vault_count > len(self.vault_files) or bool(
            self.document_scan and self.document_scan.truncated
        )


@dataclass(frozen=True, slots=True)
class _ServiceDelegationRequest:
    """The exact CLI selection offered to a running index service."""

    port: int
    exclude: list[str] | None
    json_mode: bool
    index_type: PublicSourceType
    authority: RunAuthority
    target: pathlib.Path

    @property
    def rebuild(self) -> bool:
        """Return the publication mode authorized by this exact request."""
        if self.authority is RunAuthority.AUDIT_VERIFICATION:
            raise ValueError(
                "audit verification cannot use the publication reindex transport"
            )
        return self.authority is RunAuthority.REBUILD


@dataclass(frozen=True, slots=True)
class _IndexRunRequest:
    """One source selection that may execute locally or only scan."""

    index_type: PublicSourceType
    authority: RunAuthority
    model: str | None
    exclude: list[str] | None
    target: pathlib.Path
    json_mode: bool

    @property
    def rebuild(self) -> bool:
        """Return whether this publication request has explicit rebuild authority."""
        if self.authority is RunAuthority.AUDIT_VERIFICATION:
            raise ValueError(
                "audit verification cannot use a publication index execution path"
            )
        return self.authority is RunAuthority.REBUILD


def _publication_authority(*, rebuild: bool) -> RunAuthority:
    """Bind one CLI publication request to its explicit persisted authority."""
    return RunAuthority.REBUILD if rebuild else RunAuthority.PUBLICATION


def _validate_dry_run_request(json_mode: bool, dry_run_limit: int) -> None:
    """Reject invalid sample bounds."""
    if dry_run_limit >= 0:
        return
    message = "Dry-run file limit must be zero or greater."
    if json_mode:
        _emit_json_error_and_exit(
            "index",
            "invalid_dry_run_limit",
            message,
            2,
            remediation=["Use --dry-run-limit 0 or a positive number."],
        )
    _plain(message)
    _plain("Run:")
    command = index_command(
        PublicSourceType.CODE,
        IndexCommandOptions(dry_run=True, dry_run_limit=50),
    )
    _plain(f"  {command}")
    raise typer.Exit(code=2)


def _scan_dry_run_sources(
    index_type: PublicSourceType,
    target: pathlib.Path,
    exclude: list[str] | None,
    dry_run_limit: int,
) -> _DryRunScan:
    """Discover the requested sources without opening index storage."""
    from ..api import scan_codebase

    code_scan = (
        scan_codebase(target, extra_excludes=exclude)
        if index_type in (PublicSourceType.CODE, PublicSourceType.COMBINED)
        else None
    )
    import vaultspec_rag

    document_scan = (
        vaultspec_rag.scan_documents(
            target,
            sample_limit=dry_run_limit,
            extra_excludes=exclude,
        )
        if index_type in (PublicSourceType.DOCUMENT, PublicSourceType.COMBINED)
        else None
    )
    code_files = [
        path.relative_to(target).as_posix()
        for path in sorted(code_scan.files if code_scan is not None else [])
    ]
    document_files = list(document_scan.sampled_paths) if document_scan else []
    vault_count, vault_files = (
        _scan_dry_run_vault(target, dry_run_limit)
        if index_type in (PublicSourceType.VAULT, PublicSourceType.COMBINED)
        else (0, [])
    )
    return _DryRunScan(
        code_scan, document_scan, code_files, document_files, vault_count, vault_files
    )


def _scan_dry_run_vault(target: pathlib.Path, limit: int) -> tuple[int, list[str]]:
    from vaultspec_core.core.corpus_io import corpus_read_scope

    from ..indexer._vault_prep import iter_vault_document_paths

    files: list[str] = []
    count = 0
    with corpus_read_scope(target):
        for count, path in enumerate(iter_vault_document_paths(target), start=1):
            if count <= limit:
                display_path = (
                    path.relative_to(target) if path.is_relative_to(target) else path
                )
                files.append(display_path.as_posix())
    return count, files


def _dry_run_admission(scan: ContentScanResult | None) -> dict[str, object]:
    """Project code admission evidence into the stable JSON shape."""
    counts: tuple[AdmissionCount, ...] = scan.counts if scan is not None else ()
    samples: tuple[AdmissionSample, ...] = scan.samples if scan is not None else ()
    return {
        "policy_fingerprint": scan.policy_fingerprint if scan is not None else None,
        "counts": [count.as_payload() for count in counts],
        "samples": [sample.as_payload() for sample in samples],
    }


def _dry_run_document_source(scan: _DryRunScan) -> dict[str, object]:
    """Project bounded document discovery into the stable JSON shape."""
    document_scan = scan.document_scan
    return {
        "count": document_scan.total_files if document_scan else 0,
        "files": scan.document_files,
        "truncated": bool(document_scan and document_scan.truncated),
        "membership_fingerprint": (
            document_scan.membership_fingerprint if document_scan else None
        ),
        "content_fingerprint": (
            document_scan.content_fingerprint if document_scan else None
        ),
        "policy_snapshot": document_scan.policy_snapshot if document_scan else None,
        "preprocess_rule_count": (
            document_scan.preprocess_rule_count if document_scan else 0
        ),
        "execution_mode": document_scan.execution_mode if document_scan else None,
        "preprocess_hooks": document_scan.preprocess_hooks if document_scan else None,
    }


def _emit_dry_run_json(scan: _DryRunScan) -> None:
    """Emit one structured dry-run outcome."""
    _emit_json(
        True,
        "index",
        data={
            "dry_run": True,
            "count": scan.total,
            "files": scan.files,
            "truncated": scan.truncated,
            "sources": {
                "code": {"count": len(scan.code_files), "files": scan.code_files},
                "document": _dry_run_document_source(scan),
                "vault": {
                    "count": scan.vault_count,
                    "files": scan.vault_files,
                    "truncated": scan.vault_count > len(scan.vault_files),
                },
            },
            "admission": _dry_run_admission(scan.code_scan),
        },
    )


def _render_dry_run(
    scan: _DryRunScan, index_type: PublicSourceType, limit: int
) -> None:
    """Render a bounded human-readable dry-run summary."""
    shown_files = scan.files[:limit]
    noun = "file" if scan.total == 1 else "files"
    source_description = (
        "source-code" if index_type is PublicSourceType.CODE else index_type.value
    )
    _plain(f"Dry run: {scan.total} {source_description} {noun} would be indexed.")
    if scan.code_scan is not None and scan.code_scan.counts:
        _plain("Admission summary:")
        for count in scan.code_scan.counts:
            kind = count.kind.value if count.kind is not None else "unowned"
            disposition = "admitted" if count.admitted else "rejected"
            _plain(f"  - {kind}/{disposition}/{count.reason.value}: {count.count}")
    if shown_files:
        _plain("Files shown:")
        for path in shown_files:
            _cli.console.print(f"  - {path}")
    elif scan.total:
        _plain("Files shown: none.")
    _render_hidden_dry_run_files(scan.total - len(shown_files), scan.total, index_type)


def _render_hidden_dry_run_files(
    hidden: int,
    total: int,
    index_type: PublicSourceType,
) -> None:
    """Explain a bounded human sample when additional files were discovered."""
    if hidden <= 0:
        return
    hidden_noun = "file" if hidden == 1 else "files"
    suffix = (
        "or --json for the full list."
        if index_type is PublicSourceType.CODE
        else "to request a larger bounded sample."
    )
    _plain(
        f"{hidden} more {hidden_noun} not shown. Use --dry-run-limit {total} {suffix}",
        soft_wrap=True,
    )


def _handle_dry_run(
    request: _IndexRunRequest,
    dry_run_limit: int,
    no_preprocess: bool,
) -> None:
    _validate_dry_run_request(request.json_mode, dry_run_limit)
    if no_preprocess:
        _apply_preprocess_off_env()
    scan = _scan_dry_run_sources(
        request.index_type, request.target, request.exclude, dry_run_limit
    )
    if request.json_mode:
        _emit_dry_run_json(scan)
        return
    _render_dry_run(scan, request.index_type, dry_run_limit)


def _validate_rebuild(ctx: typer.Context, json_mode: bool) -> None:
    try:
        param_source = ctx.get_parameter_source("index_type")
        type_is_explicit = getattr(param_source, "name", "") != "DEFAULT"
    except (AttributeError, LookupError) as exc:
        logger.debug("click ParameterSource probe failed: %s", exc, exc_info=True)
        type_is_explicit = True
    if not type_is_explicit:
        # Every source the flag accepts, so a new one reaches the operator
        # here instead of being accepted but never offered.
        remediation = [
            index_command(source, IndexCommandOptions(rebuild=True))
            for source in PublicSourceType
        ]
        msg = (
            "--rebuild is destructive; pass an explicit --type "
            "(vault|code|document|combined) so the scope is unambiguous. The "
            "previous behaviour silently inherited --type all "
            "from the default and dropped every collection."
        )
        if json_mode:
            _emit_json_error_and_exit(
                "index",
                "rebuild_requires_explicit_type",
                msg,
                2,
                remediation=remediation,
            )
        _plain(f"Error: {msg}")
        for line in remediation:
            _plain(f"  {line}")
        raise typer.Exit(code=2)


def _try_service_delegation(request: _ServiceDelegationRequest) -> bool:
    if request.exclude and not request.json_mode:
        _cli.console.print(
            "--exclude is ignored when using the running service.",
        )
    data = _try_http_reindex(
        request.index_type,
        request.rebuild,
        request.port,
        str(request.target),
        authority=request.authority,
        initiator_kind="cli",
    )
    if (
        isinstance(data, dict)
        and data.get("ok") is False
        and data.get("partial") is not True
    ):
        if not request.json_mode:
            _plain(
                f"Reindex {request.index_type.value} reported an error; "
                "refusing to silently fall back."
            )
        _display_service_error(data, json_mode=request.json_mode, command="index")
        raise typer.Exit(code=1)

    if data is not None:
        if request.json_mode:
            _emit_json(
                True,
                "index",
                data={
                    "via": "service",
                    "source": request.index_type.value,
                    "outcome": data,
                },
            )
        elif "job_id" in data:
            _print_job_submission(
                _index_source_label(request.index_type.value),
                data.get("job_id"),
                data.get("outcome"),
            )
            _print_check_progress()
        elif _print_service_domain_outcomes(data.get("domains")):
            pass
        else:
            rows = data.get("sources")
            if isinstance(rows, list):
                _print_index_summary(
                    cast("list[dict[str, object]]", rows), via="service"
                )
            else:
                _print_index_summary(
                    [
                        {
                            "source": request.index_type.value,
                            **data,
                        }
                    ],
                    via="service",
                )
        return True

    _display_port_unreachable_error(
        request.port,
        command="indexing",
        json_mode=request.json_mode,
        local_fallback_available=False,
    )
    raise typer.Exit(code=1)


def _borrow_gpu_refusal(error: BorrowGPUError, *, json_mode: bool) -> None:
    """Render one fail-closed borrower-coordination refusal."""
    if json_mode:
        _emit_json_error_and_exit("index", error.error, str(error), 1)
    _plain(f"Error: {error}")
    raise typer.Exit(code=1)


def _try_borrowed_in_process_indexing(
    request: _IndexRunRequest,
    *,
    requested_port: int | None,
    no_preprocess: bool,
) -> None:
    """Run the existing local index path only under borrower coordination."""

    def index_work() -> None:
        if no_preprocess:
            _apply_preprocess_off_env()
        _try_in_process_indexing(request)

    run_with_borrowed_gpu(requested_port=requested_port, work=index_work)


def _print_service_domain_outcomes(raw_domains: object) -> bool:
    """Render canonical per-domain queued or failed reindex outcomes."""
    if not isinstance(raw_domains, dict):
        return False
    domains = cast("dict[str, object]", raw_domains)
    rendered = False
    for source in INDEX_SOURCES:
        raw = domains.get(source)
        if not isinstance(raw, dict):
            continue
        domain = cast("dict[str, object]", raw)
        rendered = True
        label = _index_source_label(source)
        if domain.get("ok") is True:
            _print_job_submission(
                label,
                domain.get("job_id"),
                domain.get("outcome"),
            )
        else:
            _plain(
                f"{label}: failed: {domain.get('error_kind')}: {domain.get('detail')}"
            )
    if rendered:
        _print_check_progress()
    return rendered


def _queued_first_build(outcome: object) -> bool:
    """Whether the service admitted this queued job as the source's first build."""
    if not isinstance(outcome, dict):
        return False
    job = cast("dict[str, object]", outcome).get("job")
    if not isinstance(job, dict):
        return False
    spec = cast("dict[str, object]", job).get("spec")
    if not isinstance(spec, dict):
        return False
    return (
        cast("dict[str, object]", spec).get("effective_mode") == FIRST_BUILD_OPERATION
    )


def _print_job_submission(label: str, job_id: object, outcome: object) -> None:
    # An index of a source that was never built is a full first build, not an
    # update of something, so calling it a re-index describes work the
    # operator cannot have asked for yet.
    operation = "first build" if _queued_first_build(outcome) else "re-index"
    existing = (
        isinstance(outcome, dict)
        and cast("dict[str, object]", outcome).get("code") == "active_job_exists"
    )
    disposition = "already registered" if existing else "queued on service"
    _styled(
        f"{label} {operation} job {disposition}: ",
        (str(job_id), COMMAND),
        soft_wrap=True,
    )


def _print_check_progress() -> None:
    _styled("Check progress with: ", ("vaultspec-rag server jobs", COMMAND))


def _index_parameter_is_explicit(ctx: typer.Context, name: str) -> bool:
    try:
        source = ctx.get_parameter_source(name)
        return getattr(source, "name", "") != "DEFAULT"
    except (AttributeError, LookupError) as exc:
        logger.debug("click ParameterSource probe failed: %s", exc, exc_info=True)
        return True


def _validate_full_audit(  # noqa: PLR0913 - validates the exact CLI option set.
    ctx: typer.Context,
    *,
    json_mode: bool,
    rebuild: bool,
    dry_run: bool,
    borrow_gpu: bool,
    model: str | None,
    exclude: list[str] | None,
    no_preprocess: bool,
) -> None:
    """Require an explicit, non-publication source and option set."""
    if not _index_parameter_is_explicit(ctx, "index_type"):
        message = "--full requires an explicit --type audit scope."
        if json_mode:
            _emit_json_error_and_exit(
                "index", "audit_requires_explicit_type", message, 2
            )
        _plain(f"Error: {message}")
        raise typer.Exit(code=2)
    conflicts = [
        label
        for label, selected in (
            ("--rebuild", rebuild),
            ("--dry-run", dry_run),
            ("--borrow-gpu", borrow_gpu),
            ("--model", model is not None),
            ("--exclude", bool(exclude)),
            ("--no-preprocess", no_preprocess),
        )
        if selected
    ]
    if not conflicts:
        return
    message = f"--full cannot be combined with {', '.join(conflicts)}."
    if json_mode:
        _emit_json_error_and_exit(
            "index",
            "audit_option_conflict",
            message,
            2,
            conflicts=conflicts,
        )
    _plain(f"Error: {message}")
    raise typer.Exit(code=2)


def _render_full_audit(
    result: dict[str, object],
    *,
    json_mode: bool,
) -> None:
    data = {"mode": "audit_verification", "via": "service", **result}
    ok = result.get("ok") is True
    if json_mode:
        _emit_json(
            ok,
            "index",
            data=data,
            error=None if ok else "audit_verification_failed",
            message=None if ok else "Canonical publication verification failed.",
        )
        if not ok:
            raise typer.Exit(code=1)
        return

    raw_domains = result.get("domains")
    if isinstance(raw_domains, dict):
        domains = cast("dict[str, object]", raw_domains)
        for source in INDEX_SOURCES:
            raw = domains.get(source)
            if not isinstance(raw, dict):
                continue
            domain = cast("dict[str, object]", raw)
            label = _index_source_label(source)
            if domain.get("ok") is True:
                _plain(
                    f"{label} audit: consistent "
                    f"({domain.get('matched_points', 0)}/"
                    f"{domain.get('expected_points', 0)} points)."
                )
            else:
                _plain(
                    f"{label} audit: {domain.get('status', 'failed')}: "
                    f"{domain.get('message') or domain.get('error_kind') or 'drift'}"
                )
    if not ok:
        raise typer.Exit(code=1)


def _handle_full_audit(
    source: PublicSourceType,
    target: pathlib.Path,
    port: int | None,
    *,
    json_mode: bool,
) -> None:
    if port is None:
        service = resolve_data_plane_service()
        if service.reachable and not service.version.is_compatible:
            _display_service_version_error(
                service.version,
                command="index",
                json_mode=json_mode,
            )
            raise typer.Exit(code=1)
        port = service.port
    if port is None:
        message = (
            "Full audit verification requires the running service that owns "
            "the active index store."
        )
        if json_mode:
            _emit_json_error_and_exit(
                "index",
                "audit_service_required",
                message,
                1,
                remediation=[server_status_command()],
            )
        _plain(f"Error: {message}")
        raise typer.Exit(code=1)

    result = _try_http_index_audit(
        source,
        port,
        str(target),
        authority=RunAuthority.AUDIT_VERIFICATION,
    )
    if result is None:
        _display_port_unreachable_error(
            port,
            command="index audit",
            json_mode=json_mode,
            local_fallback_available=False,
        )
        raise typer.Exit(code=1)
    _render_full_audit(result, json_mode=json_mode)


@app.command(
    "index",
    help=(
        "Build or update the vault, code, and extracted-document search indexes. "
        "Uses the running service, or --borrow-gpu for explicit local GPU work."
    ),
)
def handle_index(  # noqa: PLR0913 - Typer exposes the stable public CLI option schema.
    ctx: typer.Context,
    index_type: Annotated[
        str,
        typer.Option(
            "--type",
            help=(
                "What to index: vault, code, document, or combined. "
                "Aliases: docs, codebase, all."
            ),
            show_default=True,
        ),
    ] = "all",
    model: Annotated[
        str | None,
        typer.Option("--model", help="Override the embedding model name."),
    ] = None,
    rebuild: Annotated[
        bool,
        typer.Option(
            "--rebuild",
            help="Delete the selected index data before rebuilding it.",
        ),
    ] = False,
    full: Annotated[
        bool,
        typer.Option(
            "--full",
            help=(
                "Verify every stored payload against existing canonical proof "
                "through the running service; never creates or repairs proof."
            ),
        ),
    ] = False,
    port: PortOption = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Preview the files admitted by the selected index source.",
        ),
    ] = False,
    dry_run_limit: Annotated[
        int,
        typer.Option(
            "--dry-run-limit",
            help=(
                "Maximum paths in human dry-run output and per vault or document "
                "source in JSON. JSON includes every admitted code path."
            ),
            show_default=True,
        ),
    ] = 50,
    exclude: Annotated[
        list[str] | None,
        typer.Option(
            "--exclude",
            help="Ad-hoc exclusion pattern (repeatable, gitignore syntax).",
        ),
    ] = None,
    borrow_gpu: Annotated[
        bool,
        typer.Option(
            "--borrow-gpu",
            help=(
                "Acquire a borrower lease, pause a compatible running service, "
                "then run this index command locally before resuming it."
            ),
        ),
    ] = False,
    no_preprocess: Annotated[
        bool,
        typer.Option(
            "--no-preprocess",
            help=(
                "Load no document-preprocessing rules for this in-process index "
                "run (VAULTSPEC_RAG_PREPROCESS=off). Applies to in-process "
                "indexing only; a running service uses the preprocess mode it "
                "was started with."
            ),
        ),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            help="Show model loading and indexing progress messages.",
        ),
    ] = False,
    json_mode: JsonMode = False,
) -> None:
    """Index vault documents and/or codebase chunks."""
    if not verbose:
        _suppress_hf_progress()
    state: CLIState = ctx.obj
    target = state.target
    if full:
        _validate_full_audit(
            ctx,
            json_mode=json_mode,
            rebuild=rebuild,
            dry_run=dry_run,
            borrow_gpu=borrow_gpu,
            model=model,
            exclude=exclude,
            no_preprocess=no_preprocess,
        )
        source = _parse_index_source(
            index_type,
            command="index",
            json_mode=json_mode,
        )
        _handle_full_audit(source, target, port, json_mode=json_mode)
        return
    source = _parse_index_source(
        index_type,
        command="index",
        json_mode=json_mode,
    )
    authority = _publication_authority(rebuild=rebuild)

    if dry_run:
        _handle_dry_run(
            _IndexRunRequest(source, authority, model, exclude, target, json_mode),
            dry_run_limit,
            no_preprocess,
        )
        return

    if rebuild:
        _validate_rebuild(ctx, json_mode)

    request = _IndexRunRequest(source, authority, model, exclude, target, json_mode)
    if borrow_gpu:
        try:
            _try_borrowed_in_process_indexing(
                request,
                requested_port=port,
                no_preprocess=no_preprocess,
            )
        except BorrowGPUError as exc:
            _borrow_gpu_refusal(exc, json_mode=json_mode)
        return

    if port is None:
        service = resolve_data_plane_service()
        if service.reachable and not service.version.is_compatible:
            # Refuse instead of falling through to the in-process path. A daemon
            # of another release still owns the store and the writer lock, so
            # indexing around it would contend with a process this build cannot
            # speak to - a worse outcome than stopping.
            _display_service_version_error(
                service.version,
                command="index",
                json_mode=json_mode,
            )
            raise typer.Exit(code=1)
        port = service.port

    # A preprocess flag only shapes an in-process run. When a service will
    # handle this index (an explicit or auto-detected port), the daemon
    # preprocesses under its own start-time mode, so warn loudly that the flag
    # does not apply rather than silently accepting it - the run still proceeds.
    if no_preprocess and port is not None:
        _warn_preprocess_flag_ignored_when_delegating(json_mode)

    if port is not None and _try_service_delegation(
        _ServiceDelegationRequest(
            port,
            exclude,
            json_mode,
            source,
            authority,
            target,
        )
    ):
        return

    # Local indexing needs borrower authority the operator did not request.
    exit_with_error(
        "index",
        "borrow_gpu_required",
        "No compatible running service is available for delegated indexing. "
        "Start a compatible service, or explicitly rerun with --borrow-gpu.",
        1,
        json_mode=json_mode,
    )


def _try_in_process_indexing(request: _IndexRunRequest) -> None:
    import contextlib

    import vaultspec_rag

    from ..progress import NullProgressReporter, RichProgressReporter

    # Progress is human output and stdout is the result channel, so a --json
    # run reports none of it. Emitting it there put prose ahead of the envelope
    # on the one path that promises exactly one structured document, and a
    # broker parsing stdout got a syntax error instead of an outcome.
    reporter_ctx: AbstractContextManager[ProgressReporter] = (
        contextlib.nullcontext(NullProgressReporter())
        if request.json_mode
        else RichProgressReporter(_cli.console)
    )
    with reporter_ctx as reporter:
        reporter.phase_start("resolve workspace", 1)
        reporter.advance(1)
        reporter.phase_end()

        try:
            v_res, c_res, d_res, all_outcomes = _execute_source_indexing(
                vaultspec_rag,
                request=request,
                reporter=reporter,
            )
        except VaultStoreLockedError as exc:
            if request.json_mode:
                _emit_json_error_and_exit(
                    "index",
                    "rebuild_locked" if request.rebuild else "index_locked",
                    "Cannot update the index because the local index is busy.",
                    1,
                    db_path=str(exc.db_path),
                    index_type=request.index_type.value,
                    remediation=[
                        server_status_command(),
                        "Use --port with a running service for concurrent work.",
                        "Retry after the current index operation finishes.",
                    ],
                )
            _plain(_format_local_index_busy_message("update the index"))
            raise typer.Exit(code=1) from None
        except InsufficientDiskSpaceError as exc:
            # A RuntimeError subclass: without this branch the disk
            # preflight refusal would fall into the GPU-error handler
            # and be misdiagnosed as a torch problem.
            if request.json_mode:
                _emit_json_error_and_exit(
                    "index",
                    "disk_preflight_failed",
                    str(exc),
                    1,
                    index_type=request.index_type.value,
                    remediation=[
                        "vaultspec-rag server storage survey",
                        "vaultspec-rag server storage prune --dry-run",
                        "Free disk space on the store volume and retry.",
                    ],
                )
            _plain(f"Error: {exc}")
            raise typer.Exit(code=1) from None
        except (ImportError, RuntimeError) as e:
            _handle_gpu_error(e, command="index", json_mode=request.json_mode)

    in_process_sources = _collect_index_rows(
        v_res, c_res, d_res, all_outcomes, rebuild=request.rebuild
    )

    if request.json_mode:
        _emit_json(
            True,
            "index",
            data={
                "via": "in-process",
                "sources": in_process_sources,
                "partial": any(row.get("ok") is False for row in in_process_sources),
            },
        )
        return

    _print_index_summary(
        [row for row in in_process_sources if row.get("ok") is not False],
        via="in-process",
    )
    _render_failed_index_rows(in_process_sources)


def _collect_index_rows(
    vault_result: IndexResult | None,
    code_result: IndexResult | None,
    document_result: IndexResult | None,
    all_outcomes: AllIndexOutcomes | None,
    *,
    rebuild: bool,
) -> list[dict[str, object]]:
    """Build non-collapsing per-domain rows for CLI output."""
    rows: list[dict[str, object]] = []
    for source, result in (
        ("vault", vault_result),
        ("code", code_result),
        ("document", document_result),
    ):
        if result is None:
            continue
        row = _index_result_row(source, result, rebuild=rebuild)
        if source == "code":
            row.update(
                preprocess_ok=result.preprocess_ok,
                preprocess_skipped=result.preprocess_skipped,
                preprocess_failures=result.preprocess_failures,
            )
        if source == "document":
            row["metadata_non_string"] = dict(result.metadata_non_string)
        if result.reuse is not None:
            row["reuse"] = result.reuse
        rows.append(row)
    if all_outcomes is None:
        return rows
    for source, outcome in (
        ("vault", all_outcomes.vault),
        ("code", all_outcomes.code),
        ("document", all_outcomes.document),
    ):
        rows.append(
            _index_result_row(source, outcome.result, rebuild=rebuild)
            if outcome.result is not None
            else {"source": source, "ok": False, "error": outcome.error}
        )
    return rows


def _render_failed_index_rows(rows: list[dict[str, object]]) -> None:
    for row in rows:
        if row.get("ok") is not False:
            continue
        _plain(f"{_index_source_label(str(row['source']))}: failed: {row['error']}")


def _execute_source_indexing(
    api: ModuleType,
    *,
    request: _IndexRunRequest,
    reporter: ProgressReporter,
) -> tuple[
    IndexResult | None,
    IndexResult | None,
    IndexResult | None,
    AllIndexOutcomes | None,
]:
    """Execute exactly one canonical source selection without fallback."""
    from ..api import AllIndexOptions, CodeIndexOptions, DocumentIndexOptions

    if request.index_type is PublicSourceType.COMBINED:
        return (
            None,
            None,
            None,
            api.index_all(
                request.target,
                AllIndexOptions(
                    clean=request.rebuild,
                    reporter=reporter,
                    model_name=request.model,
                    extra_excludes=request.exclude,
                ),
            ),
        )
    if request.index_type is PublicSourceType.VAULT:
        return (
            api.index(
                request.target,
                clean=request.rebuild,
                reporter=reporter,
                model_name=request.model,
            ),
            None,
            None,
            None,
        )
    if request.index_type is PublicSourceType.CODE:
        return (
            None,
            api.index_codebase(
                request.target,
                CodeIndexOptions(
                    clean=request.rebuild,
                    reporter=reporter,
                    model_name=request.model,
                    extra_excludes=request.exclude,
                ),
            ),
            None,
            None,
        )
    return (
        None,
        None,
        api.index_documents(
            request.target,
            DocumentIndexOptions(
                clean=request.rebuild,
                reporter=reporter,
                model_name=request.model,
                extra_excludes=request.exclude,
            ),
        ),
        None,
    )


def _index_result_row(
    source: str,
    result: IndexResult,
    *,
    rebuild: bool,
) -> dict[str, object]:
    """Project one real IndexResult into the stable CLI row shape.

    Carries the requested and effective operations under the names the
    service-owned job records use, so one vocabulary covers both routes. They
    differ only where a source that had never been built ran its first full
    build for an incremental request.
    """
    requested = (JobMode.REBUILD if rebuild else JobMode.INCREMENTAL).value
    return {
        "source": source,
        "ok": True,
        "added": result.added,
        "updated": result.updated,
        "removed": result.removed,
        "total": result.total,
        "duration_ms": result.duration_ms,
        "requested_mode": requested,
        "effective_mode": FIRST_BUILD_OPERATION if result.first_build else requested,
    }


@app.command(
    "clean",
    help=(
        "Delete selected index data without rebuilding it. "
        "Does not load models or use the GPU."
    ),
)
def handle_clean(
    ctx: typer.Context,
    clean_type: Annotated[
        str,
        typer.Argument(
            help=(
                "What to delete: vault, code, document, or combined/all. "
                "Required so nothing is deleted by accident."
            ),
        ),
    ],
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Confirm the destructive wipe without prompting.",
        ),
    ] = False,
    json_mode: Annotated[
        bool,
        typer.Option(
            "--json",
            help=(
                f"{JSON_OPTION_HELP} Requires --yes "
                "so no prompt interrupts the JSON output."
            ),
        ),
    ] = False,
) -> None:
    """Delete selected index data without rebuilding it."""
    state: CLIState = ctx.obj
    target = state.target
    source = _parse_index_source(
        clean_type,
        command="clean",
        json_mode=json_mode,
    )
    canonical_clean_type = index_source_option(source)
    if json_mode and not yes:
        _emit_json_error_and_exit(
            "clean",
            "json_requires_yes",
            "--json requires --yes so the command can write one JSON result "
            "without an interactive confirmation prompt.",
            2,
        )
    if not yes:
        try:
            confirmed = typer.confirm(
                f"Delete {clean_type} search index data for {target}?",
                default=False,
            )
        except typer.Abort:
            _cli.console.print("Clean cancelled.")
            raise typer.Exit(code=1) from None
        if not confirmed:
            _cli.console.print("Clean cancelled.")
            raise typer.Exit(code=1)

    import vaultspec_rag

    try:
        cleared_raw = vaultspec_rag.clean(
            target,
            clean_type=canonical_clean_type,
            registry=get_registry(),
        )
    except VaultStoreLockedError as exc:
        if json_mode:
            _emit_json_error_and_exit(
                "clean",
                "clean_locked",
                "Cannot clean the index because the local index is busy.",
                1,
                db_path=str(exc.db_path),
                clean_type=source.value,
                remediation=[
                    server_status_command(),
                    "Stop the service if you need exclusive cleanup.",
                    "Retry after the current index operation finishes.",
                ],
            )
        _plain(_format_local_index_busy_message("clean the index"))
        raise typer.Exit(code=1) from None
    except JobError as exc:
        remedy = remediation(exc.error_kind)
        _display_service_error(
            {
                "error": exc.error_kind.value,
                "message": exc.detail,
                "clean_type": source.value,
                "remediation": [remedy] if remedy else None,
            },
            json_mode=json_mode,
            command="clean",
        )
        raise typer.Exit(code=1) from None

    cleared = [s.lower() for s in cleared_raw]

    if json_mode:
        _emit_json(
            True,
            "clean",
            data={
                "clean_type": clean_type,
                "source": source.value,
                "cleared": cleared,
            },
        )
        return

    _cli.console.print("Clean summary")
    for source in cleared:
        label = _index_source_label(source)
        _plain(f"{label} index: empty.")
