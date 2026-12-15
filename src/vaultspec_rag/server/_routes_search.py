"""The ``POST /search`` route: dispatch, availability classification, timing.

Owns everything specific to serving one search request: canonical-source
dispatch (``vault``/``code``/``document``/``combined``), the index-state and
summary shaping a response carries, empty-result diagnostics, and the
availability classification that recovers an instantaneous missing-collection
observation into a stable 503 rather than surfacing a raw client exception.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from math import ceil
from typing import TYPE_CHECKING, Any, cast

from anyio.to_thread import run_sync as _run_in_thread
from qdrant_client.http.exceptions import (
    ApiException,
    ResponseHandlingException,
)
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse

import vaultspec_rag.server as _m

from .._operator_commands import (
    server_status_command,
)
from .._root_presence import root_is_missing
from .._search_disk_check import capture_hit_publications, verify_search_hits
from .._search_state import (
    MAX_SEARCH_EVIDENCE_ITEMS,
    AbsenceAuthority,
    FreshnessWaitPolicy,
    GenerationEvidence,
    IndexFreshness,
    SearchAvailability,
    SearchAvailabilityCause,
    SearchReasonCode,
    SearchSourceFact,
    SearchWaitCause,
    WaitObservation,
    root_missing_response,
    search_readiness_block,
)
from .._source_types import (
    INDEX_SOURCES,
    PublicSourceType,
)
from .._store_locks import VaultStoreLockedError
from ..concurrency import get_search_limiter
from ..logging_config import log_event
from ..search._outcomes import (
    COMBINED_SEARCH_FAILED,
)
from ..search._result_shaping import (
    PHASE_EMBEDDING,
    PHASE_MODEL_LOAD,
    PHASE_POSTPROCESS,
    PHASE_PROJECT_LEASE,
    PHASE_QDRANT,
    PHASE_RERANK,
)
from ..search._validation import (
    InvalidFilterForSearchTypeError,
    InvalidPreferValueError,
    SearchFilterOptions,
    validate_search_filters,
)
from ..service import RegistryFullError, ServiceRegistry
from ..service_quiesce import QuiesceAdmissionClosedError
from . import _search_route_availability as route_availability
from ._auth import require_token
from ._runtime import get_request_runtime
from ._search_activity import (
    SearchActivityAdmissionError,
    SearchActivityCompletion,
    SearchActivityRequest,
    SearchActivityStart,
    SearchActivityTicket,
)
from ._search_request import (
    SearchRequest,
    SearchRouteError,
    normalise_search_request,
    read_search_payload,
)
from ._search_route_availability import (
    SearchAvailabilityRequestFacts,
    SearchIndexStateInput,
    acquire_search_integrity_snapshot,
)
from ._search_route_availability import (
    classify_search_result as _classify_search_result,
)
from ._search_route_availability import (
    readiness_snapshot as _readiness_snapshot,
)
from ._search_route_availability import (
    run_search_with_availability as _run_search_with_availability,
)
from ._search_route_availability import (
    search_index_state_for_route as _search_index_state,
)
from ._search_route_availability import (
    search_integrity_for_route as _search_integrity,
)
from ._state import search_activity_ledger

if TYPE_CHECKING:
    from starlette.requests import Request

    from .._source_types import IndexSource
    from ..service import ServiceRegistry
    from ..service_quiesce import QuiesceSnapshot
    from ._search_availability import SearchResponseClassification, SearchStatusCode
    from ._search_readiness import (
        PublicationTarget,
        ReadinessRevisionRegistry,
        ReadinessRevisionSnapshot,
    )

logger = logging.getLogger("vaultspec_rag.server")

__all__ = ["search_route"]


@dataclass(frozen=True, slots=True)
class SearchRouteResult:
    """One completed search response and its bounded-review measurements."""

    result: dict[str, object]
    status_code: int
    total_seconds: float
    availability_cause: SearchAvailabilityCause | None


def _attach_route_waits(
    result: dict[str, object], waits: tuple[WaitObservation, ...]
) -> None:
    """Append route-owned waits to every carried concrete source fact."""
    readiness = result.get("readiness")
    if not isinstance(readiness, dict):
        return
    readiness_block = cast("dict[str, object]", readiness)
    sources = readiness_block.get("sources")
    if not isinstance(sources, list):
        return
    additions = [wait.as_dict() for wait in waits]

    def attach(source: dict[object, object]) -> None:
        source["waits"] = _merged_route_waits(source.get("waits"), additions)

    for source in cast("list[object]", sources):
        if isinstance(source, dict):
            attach(cast("dict[object, object]", source))
    domains = result.get("domains")
    if isinstance(domains, dict):
        for domain in cast("dict[object, object]", domains).values():
            if not isinstance(domain, dict):
                continue
            domain_block = cast("dict[str, object]", domain)
            source = domain_block.get("readiness")
            if isinstance(source, dict):
                attach(cast("dict[object, object]", source))


def _merged_route_waits(
    existing: object, additions: list[dict[str, object]]
) -> list[object]:
    carried = list(cast("list[object]", existing)) if isinstance(existing, list) else []
    route_owned: list[dict[str, object]] = []
    for addition in additions:
        if addition not in route_owned:
            route_owned.append(addition)
    route_owned = route_owned[-MAX_SEARCH_EVIDENCE_ITEMS:]
    prior = [item for item in carried if item not in route_owned]
    prior_capacity = MAX_SEARCH_EVIDENCE_ITEMS - len(route_owned)
    return [*prior[:prior_capacity], *route_owned]


def _backend_unavailable_result(
    request: SearchRequest, port: int | None
) -> dict[str, object]:
    """Render a proven backend refusal without inferring index state."""
    sources = request.sources
    remediation = server_status_command(port, verbose=True)
    facts = tuple(
        SearchSourceFact(
            source=source,
            availability=SearchAvailability.UNAVAILABLE,
            index_freshness=IndexFreshness.UNVERIFIABLE,
            absence_authority=AbsenceAuthority.NON_AUTHORITATIVE,
            reason_code=SearchReasonCode.BACKEND_UNAVAILABLE,
            retryable=True,
            remediation=remediation,
        )
        for source in sources
    )
    return {
        "ok": False,
        "error": SearchReasonCode.BACKEND_UNAVAILABLE,
        "message": "The search storage backend is temporarily unavailable.",
        "request_id": request.request_id,
        "retryable": True,
        "readiness": search_readiness_block(facts),
        "remediation": remediation,
    }


def _complete_backend_unavailable(
    request: SearchRequest,
    port: int | None,
    exc: BaseException,
    *,
    total_seconds: float,
    activity_waits: tuple[WaitObservation, ...],
) -> SearchRouteResult:
    """Finish one proven storage refusal as a stable route outcome."""
    result = _backend_unavailable_result(request, port)
    _attach_route_waits(result, activity_waits)
    _m.incr("search_total")
    _m.observe("search_last_duration_seconds", total_seconds)
    log_event(
        logger,
        "service.search",
        "unavailable",
        fields={
            "status_code": 503,
            "error": SearchReasonCode.BACKEND_UNAVAILABLE,
            "request_id": request.request_id,
            "source": request.search_type.value,
            "search_type": request.search_type.value,
            "root": request.root,
            "results": 0,
            "exception_type": type(exc).__name__,
            "total_seconds": f"{total_seconds:.3f}",
        },
    )
    return SearchRouteResult(
        result=result,
        status_code=503,
        total_seconds=total_seconds,
        availability_cause=SearchAvailabilityCause.STORAGE_BACKEND,
    )


class FreshnessAdmissionOutcome(StrEnum):
    """Bounded publication-admission outcomes."""

    IMMEDIATE = "immediate"
    SATISFIED = "satisfied"
    TIMEOUT = "timeout"
    UNVERIFIABLE = "unverifiable"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class FreshnessAdmission:
    """One request's result from one exact readiness-registry lifetime."""

    outcome: FreshnessAdmissionOutcome
    readiness: ReadinessRevisionRegistry | None = None
    target: PublicationTarget | None = None
    snapshot: ReadinessRevisionSnapshot | None = None
    targets: tuple[PublicationTarget, ...] = ()
    snapshots: tuple[ReadinessRevisionSnapshot, ...] = ()
    waited_seconds: float = 0.0


@dataclass(slots=True)
class SearchActivityFinalization:
    """Mutable route-local state finalized exactly once at route exit."""

    result: dict[str, object] | None = None
    status_code: int = 500
    total_seconds: float | None = None
    outcome: str | None = None
    availability_cause: SearchAvailabilityCause | None = None
    error_code: str | None = "unhandled_search_route_exception"
    error_message: str | None = None


def _complete_classified_search(
    classification: SearchResponseClassification,
    *,
    facts: SearchAvailabilityRequestFacts,
    registry: ServiceRegistry,
    total_seconds: float,
) -> tuple[dict[str, object], SearchStatusCode]:
    """Complete watcher and log effects from one classification decision."""
    result = classification.response
    # The classifier owns the canonical failure code and evidence. HTTP owns
    # only the protocol mapping of that code; it must not inherit the legacy
    # classifier's blanket 503 when the canonical state is a rebuild conflict.
    # Capacity remains 503 while no canonical reset deadline can justify 429.
    root = facts.root
    source = facts.source
    # A root deleted while its search ran fails for that reason alone, and
    # retrying, indexing or watching it again cannot help.
    if result.get("ok") is False and root_is_missing(root):
        result = root_missing_response(
            root, request_id=facts.request_id, port=facts.port
        )
    response_status = _search_response_status(result)
    _m._ensure_watcher_soon(root, registry)
    hits = result.get("results")
    hit_count = len(cast("list[object]", hits)) if isinstance(hits, list) else 0
    unavailable = (
        response_status == 503
        and result.get("error") == SearchReasonCode.INDEX_UNAVAILABLE
    )
    log_event(
        logger,
        "service.search",
        "unavailable" if unavailable else "completed",
        fields={
            "status_code": response_status,
            **({"error": SearchReasonCode.INDEX_UNAVAILABLE} if unavailable else {}),
            **(
                {"availability_cause": classification.availability_cause}
                if classification.availability_cause is not None
                else {}
            ),
            "request_id": facts.request_id,
            "source": source,
            "search_type": source,
            "root": root,
            "results": hit_count,
            "matching_index_jobs": len(classification.matching_jobs),
            "matching_index_job_ids": ",".join(
                job.id for job in classification.matching_jobs
            ),
            "matching_index_jobs_truncated": classification.matching_jobs_truncated,
            "total_seconds": f"{total_seconds:.3f}",
        },
    )
    return result, response_status


def _activity_timings(
    result: dict[str, object],
    total_seconds: float,
) -> dict[str, object]:
    """Extract scalar route and phase timing without retaining a result body."""
    timings: dict[str, object] = {"server_total_seconds": total_seconds}
    timing = result.get("timing")
    if not isinstance(timing, dict):
        return timings
    timing_values = cast("dict[object, object]", timing)
    for key, value in timing_values.items():
        if key != "phases":
            timings[str(key)] = value
    phases = timing_values.get("phases")
    if isinstance(phases, dict):
        phase_values = cast("dict[object, object]", phases)
        timings.update({str(key): value for key, value in phase_values.items()})
    return timings


def _activity_outcome(result: dict[str, object], status_code: int) -> str:
    """Classify one terminal response for bounded activity review."""
    error = result.get("error")
    if error in (
        SearchReasonCode.INDEX_UNAVAILABLE,
        SearchReasonCode.INDEX_TRANSITION,
        SearchReasonCode.QUIESCE_ADMISSION_CLOSED,
    ):
        return "unavailable"
    if error == COMBINED_SEARCH_FAILED:
        return "combined_failed"
    if error in ("registry_full", "local_store_locked"):
        return "admission_failed"
    if status_code >= 500 or error is not None:
        return "failed"
    return "partial_success" if result.get("partial") is True else "success"


def _finish_search_activity(
    ticket: SearchActivityTicket,
    finalization: SearchActivityFinalization,
) -> None:
    """Converge every route exit on the process-owned ledger terminal write."""
    body = finalization.result or {}
    hits = body.get("results")
    count = len(cast("list[object]", hits)) if isinstance(hits, list) else None
    resolved_status = finalization.status_code
    resolved_outcome = finalization.outcome or _activity_outcome(body, resolved_status)
    resolved_error = finalization.error_code
    if resolved_error is None:
        raw_error = body.get("error")
        resolved_error = raw_error if isinstance(raw_error, str) else None
    resolved_message = finalization.error_message
    if resolved_message is None:
        raw_message = body.get("message")
        resolved_message = raw_message if isinstance(raw_message, str) else None
    timings = (
        _activity_timings(body, finalization.total_seconds)
        if finalization.total_seconds is not None
        else None
    )
    search_activity_ledger().finish(
        ticket,
        completion=SearchActivityCompletion(
            outcome=resolved_outcome,
            status_code=resolved_status,
            result_count=count,
            timings=timings,
            availability_cause=finalization.availability_cause,
            error_code=resolved_error,
            error_message=resolved_message,
            response=finalization.result,
        ),
    )


def _dispatch_public_search(
    request: SearchRequest,
    registry: ServiceRegistry,
    notes: dict[str, object],
) -> tuple[list[Any], dict[str, float], Any | None]:
    """Dispatch one canonical source without adapter fallback."""
    from .._public_search import (
        CodeCombinedSearchFilters,
        CombinedSearchRequest,
        DocumentCombinedSearchFilters,
        DocumentSearchRequest,
        VaultCombinedSearchFilters,
        search_combined_timed,
        search_documents_timed,
    )
    from ..api import (
        CodebaseSearchRequest,
        VaultSearchRequest,
        search_codebase_timed,
        search_vault_timed,
    )

    if request.search_type is PublicSourceType.VAULT:
        results, timings = search_vault_timed(
            VaultSearchRequest(
                root_dir=request.root,
                query=request.query,
                top_k=request.top_k,
                doc_type=request.payload.get("doc_type"),
                feature=request.payload.get("feature"),
                date=request.payload.get("date"),
                tag=request.payload.get("tag"),
                intent=request.payload.get("intent"),
                like_ids=request.payload.get("like_ids"),
                unlike_ids=request.payload.get("unlike_ids"),
            ),
            registry=registry,
        )
        return results, timings, None
    if request.search_type is PublicSourceType.CODE:
        results, timings = search_codebase_timed(
            CodebaseSearchRequest(
                root_dir=request.root,
                query=request.query,
                top_k=request.top_k,
                language=request.payload.get("language"),
                path=request.payload.get("path"),
                node_type=request.payload.get("node_type"),
                function_name=request.payload.get("function_name"),
                class_name=request.payload.get("class_name"),
                include_paths=request.payload.get("include_paths"),
                exclude_paths=request.payload.get("exclude_paths"),
                dedup_locales=request.payload.get("dedup_locales"),
                prefer=request.payload.get("prefer"),
                like_ids=request.payload.get("like_ids"),
                unlike_ids=request.payload.get("unlike_ids"),
                notes=notes,
            ),
            registry=registry,
        )
        return results, timings, None
    if request.search_type is PublicSourceType.DOCUMENT:
        results, timings = search_documents_timed(
            DocumentSearchRequest(
                root_dir=request.root,
                query=request.query,
                top_k=request.top_k,
                source_path=request.payload.get("source_path"),
                extractor_id=request.payload.get("extractor_id"),
                extractor_version=request.payload.get("extractor_version"),
                locator_kind=request.payload.get("locator_kind"),
                extractor_prefix=request.payload.get("extractor_prefix"),
                metadata_filters=request.payload.get("metadata_filters"),
            ),
            registry=registry,
        )
        return results, timings, None
    combined, timings = search_combined_timed(
        CombinedSearchRequest(
            include_documents=request.payload.get("include_documents", True),
            root_dir=request.root,
            query=request.query,
            top_k=request.top_k,
            vault_filters=VaultCombinedSearchFilters(
                doc_type=request.payload.get("doc_type"),
                feature=request.payload.get("feature"),
                date=request.payload.get("date"),
                tag=request.payload.get("tag"),
                intent=request.payload.get("intent"),
            ),
            code_filters=CodeCombinedSearchFilters(
                language=request.payload.get("language"),
                path=request.payload.get("path"),
                node_type=request.payload.get("node_type"),
                function_name=request.payload.get("function_name"),
                class_name=request.payload.get("class_name"),
                include_paths=tuple(request.payload.get("include_paths") or ()),
                exclude_paths=tuple(request.payload.get("exclude_paths") or ()),
                dedup_locales=request.payload.get("dedup_locales"),
                prefer=request.payload.get("prefer"),
            ),
            document_filters=DocumentCombinedSearchFilters(
                source_path=request.payload.get("source_path"),
                extractor_id=request.payload.get("extractor_id"),
                extractor_version=request.payload.get("extractor_version"),
                locator_kind=request.payload.get("locator_kind"),
                extractor_prefix=request.payload.get("extractor_prefix"),
                metadata_filters=request.payload.get("metadata_filters"),
            ),
        ),
        registry=registry,
    )
    return combined.results, timings, combined


def _refuse_inapplicable_filters(request: SearchRequest) -> None:
    """Hand every filter the body carries to the search domain to judge.

    Each search type takes only its own filters, so without this a filter
    sent on a search that cannot apply it would be dropped and the caller
    would get a wider answer than asked for, with nothing to say so.
    """
    payload = request.payload
    validate_search_filters(
        request.search_type,
        SearchFilterOptions(
            language=payload.get("language"),
            path=payload.get("path"),
            node_type=payload.get("node_type"),
            function_name=payload.get("function_name"),
            class_name=payload.get("class_name"),
            include_paths=payload.get("include_paths"),
            exclude_paths=payload.get("exclude_paths"),
            dedup_locales=payload.get("dedup_locales"),
            prefer=payload.get("prefer"),
            doc_type=payload.get("doc_type"),
            feature=payload.get("feature"),
            date=payload.get("date"),
            tag=payload.get("tag"),
            intent=payload.get("intent"),
            source_path=payload.get("source_path"),
            extractor_id=payload.get("extractor_id"),
            extractor_version=payload.get("extractor_version"),
            locator_kind=payload.get("locator_kind"),
            extractor_prefix=payload.get("extractor_prefix"),
            metadata_filters=payload.get("metadata_filters"),
        ),
        include_documents=payload.get("include_documents", True),
    )


def _execute_search_request(
    request: SearchRequest, registry: ServiceRegistry
) -> dict[str, object]:
    """Execute and serialize one search off the event loop."""
    _refuse_inapplicable_filters(request)
    compute_wait_started = time.perf_counter()
    ticket = registry.acquire_compute_ticket()
    compute_ticket_wait_seconds = time.perf_counter() - compute_wait_started
    try:
        integrity_snapshot = acquire_search_integrity_snapshot(request)
        fallback_sources: tuple[IndexSource, ...] = tuple(
            source for source in request.sources if source != "code"
        )
        hit_publications = (
            capture_hit_publications(request.root, fallback_sources)
            if fallback_sources
            else {}
        )
        notes: dict[str, object] = {}
        phase_started = time.perf_counter()
        results, phase_timing, combined = _dispatch_public_search(
            request,
            registry,
            notes,
        )
        search_seconds = time.perf_counter() - phase_started
        verification_started = time.perf_counter()
        verify_search_hits(request.root, results, hit_publications)
        phase_timing["hit_verification_seconds"] = (
            time.perf_counter() - verification_started
        )
        phase_started = time.perf_counter()
        indexed_count = (
            sum(
                int(phase_timing.get(f"{source}_indexed_count", 0.0))
                for source in INDEX_SOURCES
            )
            if request.search_type is PublicSourceType.COMBINED
            else int(phase_timing["indexed_count"])
        )
        integrity, integrity_repair_job_id = _search_integrity(
            request, phase_timing, integrity_snapshot
        )
        index_state = _search_index_state(
            SearchIndexStateInput(
                indexed_count=indexed_count,
                requested_root=request.root,
                search_type=request.search_type,
                published_points=phase_timing.get("published_points"),
                integrity=integrity,
                integrity_repair_job_id=integrity_repair_job_id,
                result_paths=tuple(result.location.path for result in results),
            )
        )
        index_state_seconds = time.perf_counter() - phase_started
        phase_started = time.perf_counter()
        from ._routes import search_summary

        items = [result.model_dump(mode="json") for result in results]
        response: dict[str, object] = {
            "request_id": request.request_id,
            "results": items,
            "summary": search_summary(len(results), index_state),
            "filtered": notes.get("dropped_domains"),
            "path_filter": notes.get("path_filter"),
            "timing": {
                "index_state_seconds": index_state_seconds,
                "search_seconds": search_seconds,
                "embedding_seconds": phase_timing.get(PHASE_EMBEDDING),
                "qdrant_seconds": phase_timing.get(PHASE_QDRANT),
                **(
                    {"storage_backend_seconds": phase_timing[PHASE_QDRANT]}
                    if PHASE_QDRANT in phase_timing
                    else {}
                ),
                "rerank_seconds": phase_timing.get(PHASE_RERANK),
                "postprocess_seconds": phase_timing.get(PHASE_POSTPROCESS),
                # Promoted alongside the phases above, not nested only. A
                # reshape of this dict carried the other phase keys up and left
                # these two reachable solely through "phases", which silently
                # broke the diagnostic contract a consumer reads to tell a cold
                # model load apart from a slow query.
                "model_load_seconds": phase_timing.get(PHASE_MODEL_LOAD),
                "project_lease_seconds": phase_timing.get(PHASE_PROJECT_LEASE),
                "serialization_seconds": time.perf_counter() - phase_started,
                "queue_wait_seconds": phase_timing.get("queue_wait_seconds", 0.0),
                "compute_ticket_wait_seconds": compute_ticket_wait_seconds,
                "timing_scope": "server_route",
                "phases": phase_timing,
            },
            "index_state": index_state,
        }
        if combined is not None:
            route_availability.apply_combined_search_outcome(
                response,
                combined,
                request_id=request.request_id,
                index_state=index_state,
                has_results=bool(items),
            )
        return response
    except RegistryFullError as exc:
        return _m._registry_full_error_dict(exc, registry)
    except VaultStoreLockedError as exc:
        return _m._local_store_locked_error_dict(exc)
    finally:
        ticket.release()


async def search_route(request: Request) -> JSONResponse:
    """Authenticate then dispatch one normalized search request."""
    denied = require_token(request)
    if denied is not None:
        return denied
    return await _search_route_response(request)


def _record_provisional_activity(
    ticket: SearchActivityTicket,
    payload: dict[str, object],
) -> None:
    """Write inspectable request fields before validation refines them."""
    raw_query = payload.get("query", "")
    raw_search_type = payload.get("type", "vault")
    raw_top_k = payload.get("top_k", 5)
    raw_root = payload.get("project_root")
    search_activity_ledger().update_request(
        ticket,
        request=SearchActivityRequest(
            query=raw_query if isinstance(raw_query, str) else "",
            search_type=raw_search_type
            if isinstance(raw_search_type, str)
            else "unknown",
            root=raw_root if isinstance(raw_root, str) else None,
            top_k=(
                raw_top_k
                if isinstance(raw_top_k, int) and not isinstance(raw_top_k, bool)
                else None
            ),
            inputs=payload,
        ),
    )


def _record_normalized_activity(
    ticket: SearchActivityTicket,
    search_request: SearchRequest,
) -> None:
    """Replace provisional activity metadata with validated request facts."""
    search_activity_ledger().update_request(
        ticket,
        request=SearchActivityRequest(
            query=search_request.query,
            search_type=search_request.search_type.value,
            root=str(search_request.root),
            top_k=search_request.top_k,
        ),
    )


def _record_validation_rejection(
    finalization: SearchActivityFinalization,
    error: SearchRouteError,
) -> None:
    """Set the single terminal review state for a rejected request."""
    finalization.status_code = error.response.status_code
    finalization.outcome = "validation_rejected"
    finalization.error_code = error.error_code
    finalization.error_message = error.error_message
    finalization.result = cast(
        "dict[str, object]", json.loads(bytes(error.response.body))
    )


def _capture_publication_targets(
    search_request: SearchRequest,
    readiness: ReadinessRevisionRegistry,
) -> tuple[PublicationTarget, ...] | None:
    """Capture immutable per-source convergence targets at request admission."""
    sources = search_request.sources
    targets: list[PublicationTarget] = []
    for source in sources:
        snapshot = readiness.snapshot(search_request.root, source)
        target = snapshot.publication_target()
        if target is None:
            return None
        targets.append(target)
    return tuple(targets)


async def _admit_requested_freshness(
    search_request: SearchRequest,
    registry: ServiceRegistry,
) -> FreshnessAdmission:
    """Apply the caller policy while preserving native task cancellation."""
    if search_request.freshness_policy is FreshnessWaitPolicy.IMMEDIATE:
        return FreshnessAdmission(FreshnessAdmissionOutcome.IMMEDIATE)
    from ._search_readiness import ReadinessRegistryClosedError

    try:
        readiness = registry.readiness_registry
    except RuntimeError as exc:
        if str(exc) != "readiness registry is not started":
            raise
        return FreshnessAdmission(FreshnessAdmissionOutcome.UNAVAILABLE)
    try:
        targets = await _run_in_thread(
            _capture_publication_targets,
            search_request,
            readiness,
            limiter=get_search_limiter(),
        )
        if targets is None:
            return FreshnessAdmission(
                FreshnessAdmissionOutcome.UNVERIFIABLE, readiness=readiness
            )
        wait_started = time.perf_counter()
        satisfied = await readiness.published_at_least(
            targets,
            timeout_seconds=search_request.freshness_wait_seconds,
        )
        waited_seconds = time.perf_counter() - wait_started
        if not satisfied:
            snapshots = await _run_in_thread(
                lambda: tuple(
                    readiness.snapshot(target.key.canonical_root, target.key.source)
                    for target in targets
                ),
                limiter=get_search_limiter(),
            )
            return FreshnessAdmission(
                FreshnessAdmissionOutcome.TIMEOUT,
                readiness=readiness,
                targets=targets,
                snapshots=snapshots,
                waited_seconds=waited_seconds,
            )
        target = targets[0] if len(targets) == 1 else None
        snapshot = (
            await _run_in_thread(
                readiness.snapshot,
                search_request.root,
                target.key.source,
                limiter=get_search_limiter(),
            )
            if target is not None
            else None
        )
    except ReadinessRegistryClosedError:
        return FreshnessAdmission(
            FreshnessAdmissionOutcome.UNAVAILABLE, readiness=readiness
        )
    return FreshnessAdmission(
        FreshnessAdmissionOutcome.SATISFIED,
        readiness=readiness,
        target=target,
        snapshot=snapshot,
    )


def _freshness_wait_failure(
    admission: FreshnessAdmission,
    search_request: SearchRequest,
    *,
    port: int | None,
    total_seconds: float,
) -> SearchRouteResult:
    """Return a stable typed pre-retrieval freshness failure."""
    if admission.outcome is FreshnessAdmissionOutcome.TIMEOUT:
        error = SearchReasonCode.FRESHNESS_WAIT_TIMEOUT
        message = SearchReasonCode.FRESHNESS_WAIT_TIMEOUT.label
    elif admission.outcome is FreshnessAdmissionOutcome.UNAVAILABLE:
        error = SearchReasonCode.INDEX_UNAVAILABLE
        message = "The admitted readiness lifetime closed before search could run."
    else:
        error = SearchReasonCode.INDEX_UNVERIFIABLE
        message = (
            "No canonical publication or controller target is available to wait for."
        )
    _m.incr("search_total")
    _m.observe("search_last_duration_seconds", total_seconds)
    result: dict[str, object] = {
        "ok": False,
        "error": error.value,
        "message": message,
        "retryable": True,
        "request_id": search_request.request_id,
    }
    if admission.outcome is FreshnessAdmissionOutcome.TIMEOUT:
        bound = search_request.freshness_wait_seconds
        waited = min(admission.waited_seconds, bound)
        facts = tuple(
            SearchSourceFact(
                source=target.key.source,
                availability=(
                    SearchAvailability.USABLE
                    if snapshot.publication_revision is not None
                    else SearchAvailability.UNAVAILABLE
                ),
                index_freshness=(
                    IndexFreshness.UPDATING
                    if snapshot.publication_revision is not None
                    else IndexFreshness.UNVERIFIABLE
                ),
                absence_authority=AbsenceAuthority.NON_AUTHORITATIVE,
                generation=GenerationEvidence(
                    served_generation=snapshot.published_generation,
                    observed_generation=snapshot.observed_generation,
                    desired_generation=target.generation,
                    served_revision=snapshot.publication_revision,
                    desired_revision=target.revision,
                ),
                wait_policy=FreshnessWaitPolicy.BOUNDED,
                waits=(
                    WaitObservation(
                        cause=(
                            SearchWaitCause.CONTROLLER_DEFERRAL
                            if snapshot.controller_revision is not None
                            and (
                                snapshot.publication_revision is None
                                or snapshot.controller_revision
                                > snapshot.publication_revision
                            )
                            else SearchWaitCause.INDEX_TRANSITION
                        ),
                        waited_seconds=waited,
                        configured_bound_seconds=bound,
                        remaining_bound_seconds=max(0.0, bound - waited),
                    ),
                ),
                evidence=(f"target_revision:{target.revision}",),
                reason_code=error,
                retryable=True,
                remediation=server_status_command(port, verbose=True),
            )
            for target, snapshot in zip(
                admission.targets, admission.snapshots, strict=True
            )
        )
        result["readiness"] = search_readiness_block(facts)
        result["remediation"] = server_status_command(port, verbose=True)
    return SearchRouteResult(
        result=result,
        status_code=503,
        total_seconds=total_seconds,
        availability_cause=None,
    )


def _record_worker_timing(result: dict[str, object], started_at: float) -> None:
    timing = result.get("timing")
    if not isinstance(timing, dict):
        return
    timing_block = cast("dict[str, object]", timing)
    compute_wait = timing_block.get("compute_ticket_wait_seconds")
    if isinstance(compute_wait, (int, float)) and not isinstance(compute_wait, bool):
        timing_block["worker_service_seconds"] = max(
            0.0, time.perf_counter() - started_at - float(compute_wait)
        )


async def _execute_search_route(
    search_request: SearchRequest,
    port: int | None,
    registry: ServiceRegistry,
    activity_waits: tuple[WaitObservation, ...] = (),
) -> SearchRouteResult:
    """Run, classify, and record the public response for one valid search."""
    from ._routes import canonical_job_snapshot

    started = time.perf_counter()
    admission = await _admit_requested_freshness(search_request, registry)
    if admission.outcome in (
        FreshnessAdmissionOutcome.TIMEOUT,
        FreshnessAdmissionOutcome.UNVERIFIABLE,
        FreshnessAdmissionOutcome.UNAVAILABLE,
    ):
        return _freshness_wait_failure(
            admission,
            search_request,
            port=port,
            total_seconds=time.perf_counter() - started,
        )

    # The fan-out has no single index to classify against, so it builds no
    # availability facts at all. Deriving ``source`` only on this branch is
    # what lets it stay typed as one concrete corpus: the checker narrows
    # ``search_type.value`` here and rejects the fan-out anywhere else, which
    # a cast at an unconditional construction site could only assert.
    availability_facts = (
        None
        if search_request.search_type is PublicSourceType.COMBINED
        else SearchAvailabilityRequestFacts(
            job_snapshot_before=canonical_job_snapshot(),
            root=search_request.root,
            source=search_request.search_type.value,
            request_id=search_request.request_id,
            port=port,
            readiness_snapshot=(
                admission.snapshot
                if admission.readiness is not None
                else await _run_in_thread(
                    _readiness_snapshot,
                    registry,
                    search_request.root,
                    search_request.search_type.value,
                    limiter=get_search_limiter(),
                )
            ),
            readiness_target=admission.target,
            wait_policy=search_request.freshness_policy,
        )
    )
    run = partial(_execute_search_request, search_request, registry)
    limiter_submitted = time.perf_counter()
    worker_started: list[float] = []

    def witnessed_run() -> dict[str, object]:
        started_at = time.perf_counter()
        worker_started.append(started_at)
        result = run()
        _record_worker_timing(result, started_at)
        return result

    try:
        if availability_facts is None:
            result = await _run_in_thread(witnessed_run, limiter=get_search_limiter())
            classification = None
        else:
            result, classification = await _run_search_with_availability(
                witnessed_run,
                availability_facts,
            )
    except QuiesceAdmissionClosedError as exc:
        total_seconds = time.perf_counter() - started
        result = _quiesce_admission_closed_result(
            exc.snapshot,
            request_id=search_request.request_id,
        )
        _m.incr("search_total")
        _m.observe("search_last_duration_seconds", total_seconds)
        log_event(
            logger,
            "service.search",
            "unavailable",
            fields={
                "status_code": 503,
                "error": SearchReasonCode.QUIESCE_ADMISSION_CLOSED,
                "request_id": search_request.request_id,
                "source": search_request.search_type.value,
                "search_type": search_request.search_type.value,
                "root": search_request.root,
                "results": 0,
                "total_seconds": f"{total_seconds:.3f}",
            },
        )
        return SearchRouteResult(
            result=result,
            status_code=503,
            total_seconds=total_seconds,
            availability_cause=None,
        )
    except InvalidFilterForSearchTypeError as exc:
        return _refused_filter_result(
            exc.error_code,
            str(exc),
            search_request,
            total_seconds=time.perf_counter() - started,
            details={
                "filter_kind": exc.filter_kind,
                "offending": list(exc.offending_filters),
            },
        )
    except InvalidPreferValueError as exc:
        return _refused_filter_result(
            "invalid_prefer_value",
            str(exc),
            search_request,
            total_seconds=time.perf_counter() - started,
        )
    except (ApiException, ResponseHandlingException) as exc:
        total_seconds = time.perf_counter() - started
        return _complete_backend_unavailable(
            search_request,
            port,
            exc,
            total_seconds=total_seconds,
            activity_waits=activity_waits,
        )
    total_seconds = time.perf_counter() - started
    limiter_wait = worker_started[0] - limiter_submitted if worker_started else 0.0
    timing = result.get("timing")
    if isinstance(timing, dict):
        timing["search_limiter_wait_seconds"] = limiter_wait
    _m.incr("search_total")
    _m.observe("search_last_duration_seconds", total_seconds)
    response_status = _search_response_status(result)
    if availability_facts is not None:
        classification = _classify_completed_search(
            result,
            search_request,
            availability_facts,
            classification,
            total_seconds,
        )
        if classification is not None:
            result, response_status = _complete_classified_search(
                classification,
                facts=availability_facts,
                registry=registry,
                total_seconds=total_seconds,
            )
    _attach_route_waits(result, activity_waits)
    return SearchRouteResult(
        result=result,
        status_code=response_status,
        total_seconds=total_seconds,
        availability_cause=(
            classification.availability_cause if classification is not None else None
        ),
    )


def _refused_filter_result(
    error: str,
    message: str,
    search_request: SearchRequest,
    *,
    total_seconds: float,
    details: dict[str, object] | None = None,
) -> SearchRouteResult:
    """Answer a filter the search domain refused as the caller's error, 400.

    Raised from the search itself because some refusals need the root's own
    index, such as a metadata key the root does not declare.
    """
    _m.incr("search_total")
    _m.observe("search_last_duration_seconds", total_seconds)
    return SearchRouteResult(
        result={
            "ok": False,
            "error": error,
            "message": message,
            "retryable": False,
            "request_id": search_request.request_id,
            **(details or {}),
        },
        status_code=400,
        total_seconds=total_seconds,
        availability_cause=None,
    )


def _search_response_status(
    result: dict[str, object],
) -> SearchStatusCode:
    """Map canonical search outcomes onto their stable HTTP status.

    Retrieval envelopes carry no ``ok`` key, so only a failure declares one.
    Rebuild-required/refused states conflict with the requested target. Every
    transient availability, capacity, backend, or wait failure remains 503.
    Capacity can become 429 only when a canonical enforced future reset
    deadline exists; no current response fact carries one, so neither 429 nor
    Retry-After can be truthfully emitted here.
    """
    if result.get("ok") is not False:
        return 200
    error = result.get("error")
    if error in {SearchReasonCode.REBUILD_REQUIRED, SearchReasonCode.REBUILD_REFUSED}:
        return 409
    if error == SearchReasonCode.ROOT_MISSING:
        return 410
    return 503


def _quiesce_admission_closed_result(
    snapshot: QuiesceSnapshot,
    *,
    request_id: str,
) -> dict[str, object]:
    """Render retryable admission closure without a local remediation path."""
    return {
        "ok": False,
        "error": SearchReasonCode.QUIESCE_ADMISSION_CLOSED,
        "message": SearchReasonCode.QUIESCE_ADMISSION_CLOSED.label,
        "retryable": True,
        "request_id": request_id,
        "quiesce": {
            "state": snapshot.state.value,
            "admission_epoch": snapshot.admission_epoch,
            "safe_to_borrow_gpu": snapshot.safe_to_borrow_gpu,
        },
    }


def _activity_admission_response(exc: SearchActivityAdmissionError) -> JSONResponse:
    """Render bounded ledger capacity refusal from its canonical deadline."""
    result: dict[str, object] = {
        "ok": False,
        "error": SearchReasonCode.CAPACITY_LIMITED,
        "message": "Search activity capacity is temporarily unavailable.",
        "retryable": True,
        "request_id": exc.request_id,
        "waits": [exc.wait.as_dict()],
        "remediation": "Retry after active searches complete.",
    }
    headers: dict[str, str] | None = None
    status = 503
    now = time.time()
    if (
        exc.reason == "deadline_exceeded"
        and exc.deadline is not None
        and exc.deadline > now
    ):
        status = 429
        headers = {"Retry-After": str(max(1, ceil(exc.deadline - now)))}
    return JSONResponse(result, status_code=status, headers=headers)


def _classify_completed_search(
    result: dict[str, object],
    search_request: SearchRequest,
    facts: SearchAvailabilityRequestFacts,
    classification: SearchResponseClassification | None,
    total_seconds: float,
) -> SearchResponseClassification | None:
    """Classify an ordinary completed source search after adding route timing.

    Availability classification refines a successful retrieval into an
    index-unavailable verdict, so a failed envelope is skipped on its own
    declaration.  Skipping on an absent ``results`` key instead would tie
    "did this fail" to "does the payload carry hits", which silently held
    every failure envelope at the success status.

    The ``combined`` fan-out is excluded before this point rather than tested
    here: it builds no :class:`SearchAvailabilityRequestFacts`, so the route
    cannot reach this function with it, and the exclusion is now carried by a
    type the checker enforces instead of by a condition a reader can mistake
    for redundant and drop.
    """
    if classification is not None or result.get("ok") is False:
        return classification
    result["request_id"] = search_request.request_id
    timing = result.get("timing")
    if isinstance(timing, dict):
        cast("dict[str, object]", timing)["server_total_seconds"] = total_seconds
    return _classify_search_result(result, facts)


async def _search_route_response(request: Request) -> JSONResponse:
    request_id = uuid.uuid4().hex
    # The route owns this ticket before the synchronous bounded admission
    # starts.  If asyncio cancels the await while its worker is still in
    # ``ledger.start``, the finally below can mark this same ticket terminal;
    # the worker then wakes and leaves without acquiring a phantom slot.
    activity_ticket = SearchActivityTicket(request_id=request_id)
    finalization = SearchActivityFinalization()
    try:
        try:
            await _run_in_thread(
                partial(
                    search_activity_ledger().start,
                    SearchActivityStart(
                        request_id=request_id,
                        query="",
                        search_type="unknown",
                        root=None,
                        top_k=None,
                        ticket=activity_ticket,
                    ),
                )
            )
        except SearchActivityAdmissionError as exc:
            response = _activity_admission_response(exc)
            finalization.status_code = response.status_code
            finalization.outcome = "admission_failed"
            finalization.error_code = SearchReasonCode.CAPACITY_LIMITED
            finalization.error_message = str(exc)
            return response
        payload = await read_search_payload(request)
        if isinstance(payload, SearchRouteError):
            _record_validation_rejection(finalization, payload)
            return payload.response
        _record_provisional_activity(activity_ticket, payload)
        search_request = normalise_search_request(payload, request_id)
        if isinstance(search_request, SearchRouteError):
            _record_validation_rejection(finalization, search_request)
            return search_request.response
        _record_normalized_activity(activity_ticket, search_request)
        search_began = time.monotonic()
        completed = await _execute_search_until_disconnect(
            request,
            search_request,
            request.url.port,
            get_request_runtime(request).registry,
            activity_ticket.admission_waits,
        )
        finalization.result = completed.result
        finalization.status_code = completed.status_code
        finalization.total_seconds = completed.total_seconds
        finalization.availability_cause = completed.availability_cause
        finalization.error_code = None
        from .._search_drift import served_stale_files

        runtime = get_request_runtime(request)
        files = served_stale_files(completed.result)
        audits = runtime.drift_auditor.snapshot(
            search_request.root,
            runtime.registry,
            completed.result,
            runtime.port,
            search_began,
        )
        if audits:
            completed.result["drift_audit"] = audits
        return JSONResponse(
            completed.result,
            status_code=completed.status_code,
            background=BackgroundTask(
                runtime.drift_auditor.note_served,
                search_request.root,
                files,
                runtime.registry,
            )
            if files
            else None,
        )
    except BaseException as exc:
        cancelled = isinstance(exc, asyncio.CancelledError)
        finalization.status_code = 499 if cancelled else 500
        finalization.outcome = "cancelled" if cancelled else "failed"
        finalization.error_code = exc.__class__.__name__
        finalization.error_message = str(exc)
        raise
    finally:
        _finish_search_activity(activity_ticket, finalization)


async def _execute_search_until_disconnect(
    request: Request,
    search_request: SearchRequest,
    port: int | None,
    registry: ServiceRegistry,
    activity_waits: tuple[WaitObservation, ...] = (),
) -> SearchRouteResult:
    """Cancel route work when the already-read ASGI request disconnects."""
    executing = asyncio.create_task(
        _execute_search_route(search_request, port, registry, activity_waits)
    )
    disconnected = asyncio.create_task(_wait_for_http_disconnect(request))
    try:
        done, _ = await asyncio.wait(
            (executing, disconnected),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if disconnected in done:
            # A transport failure is not a client disconnect. Observe the listener
            # first so its exception escapes unchanged; only its normal completion
            # represents ``http.disconnect``.
            await disconnected
            raise asyncio.CancelledError
        return await executing
    finally:
        for task in (executing, disconnected):
            if not task.done():
                task.cancel()
        await asyncio.gather(executing, disconnected, return_exceptions=True)


async def _wait_for_http_disconnect(request: Request) -> None:
    """Wait for the transport's terminal message after request-body consumption."""
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            return
