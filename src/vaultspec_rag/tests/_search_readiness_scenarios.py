"""Immutable canonical readiness scenarios shared by cross-surface tests.

The catalog describes service-owned facts and expected wire outcomes.  It does
not render CLI text, wrap MCP content, or classify HTTP responses; later tests
apply the same facts independently at each real boundary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

from .._search_state import (
    MAX_SEARCH_EVIDENCE_ITEMS,
    AbsenceAuthority,
    FreshnessWaitPolicy,
    GenerationEvidence,
    IndexFreshness,
    SearchAvailability,
    SearchReadinessAggregate,
    SearchReasonCode,
    SearchSourceFact,
    SearchWaitCause,
    WaitObservation,
    search_readiness_block,
)
from ..search._models import (
    DocumentSearchResult,
    ResultLocation,
    ResultText,
    SearchResult,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .._source_types import IndexSource


@dataclass(frozen=True, slots=True)
class ScenarioResult:
    """Small source-neutral result witness retained by successful scenarios."""

    source: IndexSource
    result_id: str
    text: str
    line_start: int | None = None
    line_end: int | None = None
    section: str | None = None

    def as_dict(self) -> dict[str, object]:
        """The witness as the service serves it."""
        location = ResultLocation(
            path=self.result_id,
            line_start=self.line_start,
            line_end=self.line_end,
            section=self.section,
        )
        text = ResultText(preview_excerpt=self.text, indexed_chunk_text=self.text)
        hit: SearchResult | DocumentSearchResult
        if self.source == "document":
            hit = DocumentSearchResult(
                id=self.result_id,
                title=self.result_id,
                score=0.5,
                location=location,
                text=text,
            )
        else:
            hit = SearchResult(
                id=self.result_id,
                title=self.result_id,
                score=0.5,
                location=location,
                text=text,
                source="vault" if self.source == "vault" else "codebase",
            )
        return hit.model_dump(mode="json")


@dataclass(frozen=True, slots=True)
class ScenarioFailure:
    """Stable failure fields owned by the service response."""

    code: SearchReasonCode
    message: str
    retryable: bool
    remediation: str


@dataclass(frozen=True, slots=True)
class SearchReadinessScenario:
    """One deterministic response scenario reusable by every public surface."""

    name: str
    request_id: str
    status_code: int
    source_facts: tuple[SearchSourceFact, ...]
    results: tuple[ScenarioResult, ...] = ()
    failure: ScenarioFailure | None = None
    headers: tuple[tuple[str, str], ...] = ()
    aggregate: SearchReadinessAggregate = field(init=False)

    def __post_init__(self) -> None:
        aggregate = SearchReadinessAggregate.from_sources(self.source_facts)
        object.__setattr__(self, "aggregate", aggregate)
        if not self.name or not self.request_id:
            raise ValueError("scenario name and request_id must be non-empty")
        if self.failure is None:
            if self.status_code != 200:
                raise ValueError("successful scenarios must use status 200")
        elif self.status_code == 200 or self.results:
            raise ValueError("failure scenarios must suppress results and be non-200")
        if len(self.source_facts) > MAX_SEARCH_EVIDENCE_ITEMS:
            raise ValueError("scenario sources exceed the canonical evidence bound")

    def readiness(self) -> dict[str, object]:
        """Return the canonical serializer's source and aggregate block."""
        return search_readiness_block(self.source_facts)

    def result_payloads(self) -> list[dict[str, object]]:
        return [result.as_dict() for result in self.results]


def canonical_service_envelope(
    scenario: SearchReadinessScenario,
) -> dict[str, object]:
    """Build service-owned canonical content without adapter rendering."""
    envelope: dict[str, object] = {
        "request_id": scenario.request_id,
        "readiness": scenario.readiness(),
    }
    if scenario.failure is not None:
        envelope.update(
            {
                "ok": False,
                "error": scenario.failure.code,
                "message": scenario.failure.message,
                "retryable": scenario.failure.retryable,
                "remediation": scenario.failure.remediation,
            }
        )
        return envelope
    envelope["results"] = scenario.result_payloads()
    if len(scenario.source_facts) > 1:
        results_by_source = {
            source: sum(result.source == source for result in scenario.results)
            for source in (fact.source for fact in scenario.source_facts)
        }
        domains = {
            fact.source: {
                "ok": fact.availability is SearchAvailability.USABLE,
                "results_count": results_by_source[fact.source],
                "error_kind": (
                    None
                    if fact.availability is SearchAvailability.USABLE
                    else fact.reason_code
                ),
                "detail": (
                    None
                    if fact.availability is SearchAvailability.USABLE
                    else fact.remediation
                ),
                "readiness": fact.as_dict(),
            }
            for fact in scenario.source_facts
        }
        envelope.update(
            {
                "ok": True,
                "partial": any(not domain["ok"] for domain in domains.values()),
                "domains": domains,
            }
        )
    return envelope


def _generation(source: IndexSource, *, current: bool) -> GenerationEvidence:
    served = f"{source}-published-1"
    desired = served if current else f"{source}-target-2"
    return GenerationEvidence(
        served_generation=served,
        desired_generation=desired,
        served_revision=1,
        desired_revision=1 if current else 2,
    )


def _current(source: IndexSource, *, authoritative: bool = False) -> SearchSourceFact:
    return SearchSourceFact(
        source=source,
        availability=SearchAvailability.USABLE,
        index_freshness=IndexFreshness.CURRENT,
        absence_authority=(
            AbsenceAuthority.AUTHORITATIVE
            if authoritative
            else AbsenceAuthority.NON_AUTHORITATIVE
        ),
        generation=_generation(source, current=True),
        evidence=("publication_current",),
        reason_code=SearchReasonCode.PUBLISHED_GENERATION_CURRENT,
    )


def _updating(source: IndexSource) -> SearchSourceFact:
    return SearchSourceFact(
        source=source,
        availability=SearchAvailability.USABLE,
        index_freshness=IndexFreshness.UPDATING,
        absence_authority=AbsenceAuthority.NON_AUTHORITATIVE,
        generation=_generation(source, current=False),
        evidence=("prior_publication_served", "newer_target_pending"),
        reason_code=SearchReasonCode.INDEX_TRANSITION,
        retryable=True,
    )


def _failure_fact(  # noqa: PLR0913 - canonical facts keep each authority explicit.
    source: IndexSource,
    *,
    availability: SearchAvailability,
    index_freshness: IndexFreshness,
    reason: SearchReasonCode,
    remediation: str,
    generation: GenerationEvidence | None = None,
    wait_policy: FreshnessWaitPolicy = FreshnessWaitPolicy.IMMEDIATE,
    waits: tuple[WaitObservation, ...] = (),
) -> SearchSourceFact:
    return SearchSourceFact(
        source=source,
        availability=availability,
        index_freshness=index_freshness,
        absence_authority=AbsenceAuthority.NON_AUTHORITATIVE,
        generation=generation or GenerationEvidence(),
        wait_policy=wait_policy,
        waits=waits,
        evidence=(reason,),
        reason_code=reason,
        retryable=reason is not SearchReasonCode.INDEX_NOT_BUILT
        and index_freshness is not IndexFreshness.REBUILD_REQUIRED,
        remediation=remediation,
    )


_STATUS_REMEDIATION = "vaultspec-rag server status"
_REBUILD_REMEDIATION = "vaultspec-rag index --rebuild"
_TIMEOUT_WAIT = WaitObservation(
    cause=SearchWaitCause.INDEX_TRANSITION,
    waited_seconds=2.0,
    configured_bound_seconds=2.0,
    remaining_bound_seconds=0.0,
)


def _scenarios() -> dict[str, SearchReadinessScenario]:
    current = _current("vault")
    updating = _updating("code")
    authoritative_empty = _current("document", authoritative=True)
    return {
        "current": SearchReadinessScenario(
            "current",
            "scenario-current",
            200,
            (current,),
            (
                ScenarioResult(
                    "vault",
                    "vault-1",
                    "current result",
                    line_start=12,
                    line_end=14,
                    section="Considered options",
                ),
            ),
        ),
        "updating": SearchReadinessScenario(
            "updating",
            "scenario-updating",
            200,
            (updating,),
            (ScenarioResult("code", "code-1", "prior publication result"),),
        ),
        "unavailable": SearchReadinessScenario(
            "unavailable",
            "scenario-unavailable",
            503,
            (
                _failure_fact(
                    "vault",
                    availability=SearchAvailability.UNAVAILABLE,
                    index_freshness=IndexFreshness.UNVERIFIABLE,
                    reason=SearchReasonCode.INDEX_UNAVAILABLE,
                    remediation=_STATUS_REMEDIATION,
                ),
            ),
            failure=ScenarioFailure(
                SearchReasonCode.INDEX_UNAVAILABLE,
                "The requested index is unavailable.",
                True,
                _STATUS_REMEDIATION,
            ),
        ),
        "not_built": SearchReadinessScenario(
            "not_built",
            "scenario-not-built",
            503,
            (
                _failure_fact(
                    "code",
                    availability=SearchAvailability.UNAVAILABLE,
                    index_freshness=IndexFreshness.UNVERIFIABLE,
                    reason=SearchReasonCode.INDEX_NOT_BUILT,
                    remediation=_REBUILD_REMEDIATION,
                ),
            ),
            failure=ScenarioFailure(
                SearchReasonCode.INDEX_UNAVAILABLE,
                SearchReasonCode.INDEX_NOT_BUILT.label,
                False,
                _REBUILD_REMEDIATION,
            ),
        ),
        "unverifiable": SearchReadinessScenario(
            "unverifiable",
            "scenario-unverifiable",
            503,
            (
                _failure_fact(
                    "code",
                    availability=SearchAvailability.UNAVAILABLE,
                    index_freshness=IndexFreshness.UNVERIFIABLE,
                    reason=SearchReasonCode.INDEX_UNVERIFIABLE,
                    remediation=_STATUS_REMEDIATION,
                ),
            ),
            failure=ScenarioFailure(
                SearchReasonCode.INDEX_UNVERIFIABLE,
                "Publication evidence is unavailable.",
                True,
                _STATUS_REMEDIATION,
            ),
        ),
        "rebuild_required": SearchReadinessScenario(
            "rebuild_required",
            "scenario-rebuild",
            409,
            (
                _failure_fact(
                    "document",
                    availability=SearchAvailability.UNAVAILABLE,
                    index_freshness=IndexFreshness.REBUILD_REQUIRED,
                    reason=SearchReasonCode.REBUILD_REQUIRED,
                    remediation=_REBUILD_REMEDIATION,
                ),
            ),
            failure=ScenarioFailure(
                SearchReasonCode.REBUILD_REQUIRED,
                "The requested index requires a rebuild.",
                False,
                _REBUILD_REMEDIATION,
            ),
        ),
        "bounded_timeout": SearchReadinessScenario(
            "bounded_timeout",
            "scenario-timeout",
            503,
            (
                _failure_fact(
                    "code",
                    availability=SearchAvailability.USABLE,
                    index_freshness=IndexFreshness.UPDATING,
                    reason=SearchReasonCode.FRESHNESS_WAIT_TIMEOUT,
                    remediation=_STATUS_REMEDIATION,
                    generation=_generation("code", current=False),
                    wait_policy=FreshnessWaitPolicy.BOUNDED,
                    waits=(_TIMEOUT_WAIT,),
                ),
            ),
            failure=ScenarioFailure(
                SearchReasonCode.FRESHNESS_WAIT_TIMEOUT,
                "The freshness wait reached its configured bound.",
                True,
                _STATUS_REMEDIATION,
            ),
        ),
        "capacity_limited": SearchReadinessScenario(
            "capacity_limited",
            "scenario-capacity",
            503,
            (
                _failure_fact(
                    "vault",
                    availability=SearchAvailability.CAPACITY_LIMITED,
                    index_freshness=IndexFreshness.UNVERIFIABLE,
                    reason=SearchReasonCode.CAPACITY_LIMITED,
                    remediation=_STATUS_REMEDIATION,
                ),
            ),
            failure=ScenarioFailure(
                SearchReasonCode.CAPACITY_LIMITED,
                "Search capacity is temporarily unavailable.",
                True,
                _STATUS_REMEDIATION,
            ),
        ),
        "backend_unavailable": SearchReadinessScenario(
            "backend_unavailable",
            "scenario-backend",
            503,
            (
                _failure_fact(
                    "document",
                    availability=SearchAvailability.UNAVAILABLE,
                    index_freshness=IndexFreshness.UNVERIFIABLE,
                    reason=SearchReasonCode.BACKEND_UNAVAILABLE,
                    remediation=_STATUS_REMEDIATION,
                ),
            ),
            failure=ScenarioFailure(
                SearchReasonCode.BACKEND_UNAVAILABLE,
                "The search backend is unavailable.",
                True,
                _STATUS_REMEDIATION,
            ),
        ),
        "authoritative_empty": SearchReadinessScenario(
            "authoritative_empty", "scenario-empty", 200, (authoritative_empty,)
        ),
        "mixed_combined": SearchReadinessScenario(
            "mixed_combined",
            "scenario-mixed",
            200,
            (
                current,
                updating,
                _failure_fact(
                    "document",
                    availability=SearchAvailability.UNAVAILABLE,
                    index_freshness=IndexFreshness.UNVERIFIABLE,
                    reason=SearchReasonCode.BACKEND_UNAVAILABLE,
                    remediation=_STATUS_REMEDIATION,
                ),
            ),
            (ScenarioResult("vault", "vault-1", "useful partial result"),),
        ),
    }


SEARCH_READINESS_SCENARIOS: Final[Mapping[str, SearchReadinessScenario]] = (
    MappingProxyType(_scenarios())
)

__all__ = [
    "SEARCH_READINESS_SCENARIOS",
    "ScenarioFailure",
    "ScenarioResult",
    "SearchReadinessScenario",
    "canonical_service_envelope",
]
