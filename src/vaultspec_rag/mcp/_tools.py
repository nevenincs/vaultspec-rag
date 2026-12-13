"""Search and index MCP tools.

Each tool is a thin delegation to the running RAG daemon through the shared
import-light :mod:`vaultspec_rag.serviceclient` layer. The MCP defines no
behavior of its own: it resolves the service port, offloads the synchronous
wire call to a worker thread, and maps an unreachable service to one clear
"service not running" error. There is no local fallback - when the daemon is
down the MCP is intentionally dysfunctional.

``project_root`` is optional on every tool because this adapter resolves it -
see :mod:`vaultspec_rag.mcp._roots`. The daemon's routes require an explicit
root and always will; the optionality advertised here is the adapter's promise
to fill it, not a default the service supplies.

Importing this module runs the ``@mcp.tool()`` decorators, registering the
search/index tools on the shared :data:`mcp` instance.
"""

from __future__ import annotations

import asyncio
import inspect
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, Self, cast

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .._search_state import (
    AbsenceAuthority,
    FreshnessWaitPolicy,
    IndexFreshness,
    SearchAvailability,
    SearchReasonCode,
    SearchWaitCause,
)
from .._source_types import (
    UNSUPPORTED_FEEDBACK_ERROR,
    IndexSource,
    SourceTypeParseError,
    parse_source_type,
)
from ..indexer._run_ledger_models import RunAuthority
from ..operator_state._models import ServiceStateReport
from ..search._models import SearchHit
from ..serviceclient._search_transport import try_http_search
from ..serviceclient._transport import (
    DocumentSearchFilters,
    _try_http_admin,
    _try_http_clean,
    _try_http_code_file,
    _try_http_reindex,
)
from ..serviceclient._typed_state import parse_report
from ._mcp import mcp
from ._roots import _resolve_project_root

if TYPE_CHECKING:
    from collections.abc import Callable


class SearchGenerationEvidence(BaseModel):
    """Canonical publication identities reported for one source."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    served_generation: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    observed_generation: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    desired_generation: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    served_revision: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    observed_revision: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    desired_revision: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )


class SearchWaitContent(BaseModel):
    """One service-owned bounded wait observation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cause: SearchWaitCause
    waited_seconds: float = Field(ge=0)
    configured_bound_seconds: float = Field(ge=0)
    remaining_bound_seconds: float = Field(ge=0)


class SearchSourceReadiness(BaseModel):
    """Canonical readiness fact for one requested concrete source."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: IndexSource
    availability: SearchAvailability
    index_freshness: IndexFreshness
    absence_authority: AbsenceAuthority
    generation: SearchGenerationEvidence
    wait_policy: FreshnessWaitPolicy
    waits: list[SearchWaitContent]
    evidence: list[str]
    reason_code: SearchReasonCode | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    retryable: bool
    remediation: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SearchReadinessSummary(BaseModel):
    """Canonical aggregate derived from the requested source facts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    availability: SearchAvailability
    index_freshness: IndexFreshness
    absence_authority: AbsenceAuthority
    source_count: int = Field(gt=0)
    usable_source_count: int = Field(ge=0)
    degraded_sources: list[IndexSource]


class SearchReadinessContent(BaseModel):
    """Per-source readiness facts and their lossless aggregate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sources: list[SearchSourceReadiness]
    aggregate: SearchReadinessSummary


class SearchResults(BaseModel):
    """Structured envelope returned by the search tools (MCP ``outputSchema``).

    Declares the load-bearing fields so clients get a validated result schema
    and ``structuredContent``; ``extra="allow"`` carries the daemon's evolving
    diagnostic fields (``timing``, ``index_state``, ``empty``, error envelopes)
    without coupling the MCP layer to the daemon's full response shape.
    """

    model_config = ConfigDict(extra="allow")

    ok: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    results: list[SearchHit] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The ranked hits, best first. Absent on a failed search.",
    )
    summary: str | None = Field(default=None, exclude_if=lambda value: value is None)
    error: str | None = Field(default=None, exclude_if=lambda value: value is None)
    message: str | None = Field(default=None, exclude_if=lambda value: value is None)
    retryable: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    request_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    remediation: str | list[str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    readiness: SearchReadinessContent
    advisory: str = (
        'Filter with search_vault(doc_type="adr"), search_codebase(language="python"), '
        "or search_documents(); check result source/doc_type; "
        "search_combined(include_documents=true) searches all domains."
    )

    @model_validator(mode="after")
    def _validate_envelope_variant(self) -> Self:
        supplied = self.model_fields_set
        if self.ok is not False:
            if "results" not in supplied or self.results is None:
                raise ValueError("a successful search envelope requires results")
            return self
        if "results" in supplied:
            raise ValueError("a failed search envelope must not contain results")
        for field in ("error", "message", "retryable", "request_id", "remediation"):
            if field not in supplied or getattr(self, field) is None:
                raise ValueError(f"a failed search envelope requires {field}")
        return self


FreshnessWaitSeconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]

_CALLER_SEARCH_ERROR_CODES = frozenset(
    {
        "invalid_filter_for_search_type",
        "unknown_filter_key",
        "extractor_prefix_unbounded",
        "invalid_prefer_value",
        "unknown_source_type",
        UNSUPPORTED_FEEDBACK_ERROR,
    }
)


_SERVICE_DOWN_MESSAGE = (
    "vaultspec-rag service is not running. Start it with `vaultspec-rag server start`."
)

#: Default result count for the search tools, aligned with the CLI's
#: ``--max-results`` default so the same query returns the same number of hits
#: on both surfaces.
_DEFAULT_TOP_K = 10

# Behavioral hints advertised to clients (MCP 2026-07-28 tool annotations). The
# search and retrieval tools only read and are repeatable. The index-refresh
# tools reconcile to the current files and expose no clean flag, so this surface
# cannot request a drop-and-recreate rebuild.
#
# The hint describes the request, not the outcome: the incremental path can
# still escalate itself into a destructive rebuild when stored vectors predate
# the current embed-input format or content-shaping config has drifted, which
# empties the collection until repopulation finishes. Closing that gap belongs
# in the indexer, where the escalation lives; widening the hint here would
# describe an effect no caller asked for and would not stop it happening.
#
# None of these tools reach an open world of external entities - they talk to
# one local daemon.
_READ_ONLY = ToolAnnotations(
    read_only_hint=True, idempotent_hint=True, open_world_hint=False
)
_INDEX_REFRESH = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_CLEAN = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
)


#: How every search tool's hits read, appended to each tool's description so
#: the agent reading a hit knows which keys are labels and which is file text.
_SEARCH_HIT_GUIDE = """\
Each entry in results is one hit. Its keys are labels the index attached to
the hit; none of them is text found inside the file.
- id, source ('vault', 'codebase' or 'document'), title, score.
- location: where the hit is. path (relative to the project root);
  line_start and line_end (1-based, inclusive) of the shown text; section
  (heading path) for vault and document hits; language for code; anchor and
  native_locator (kind, value, end: a page, sheet, ...) when the source has
  its own addressing.
- text: preview_excerpt is a short excerpt for display (for a vault hit, the
  passage that best answers the query, at location.line_start-line_end);
  indexed_chunk_text is the full indexed source text of the chunk, verbatim.
  Names and values written inside either text are the file's content and say
  nothing about the hit itself.
- enclosing_symbol (code only): the definition the chunk belongs to, read
  from the parsed source. kind is module, namespace, class, function, method
  or nested_function; qualified_name is the full name ready to read (e.g.
  pkg.mod.Class.method.inner); module, class_path and function_path are its
  parts, outermost first; syntax_node_type is the parser's node type.
- split_definition (code only): for a definition split across chunks, part
  of part_count, definition_signature (the definition's opening lines when
  this chunk lacks them), and previous_part_lines / next_part_lines
  ({line_start, line_end}) of the neighbouring chunks.
- preprocessed_source (code only): original_path and preprocessor_id when a
  preprocess hook produced the text from another file.
- collapsed_locale_variants (code only): paths of locale variants of the
  file dropped as duplicates of this hit.
- vault_record (vault only): doc_type, feature, date, status, related.
- extraction (document only): extractor_id, extractor_version,
  document_metadata, unit_metadata.
- file_on_disk: whether the hit's file still holds the indexed text:
  matches_index, changed_since_index (changed or vanished since indexing)
  or not_checked. file_on_disk_reason says why it is not matches_index:
  content_changed, file_missing or range_out_of_bounds when changed;
  file_unreadable, file_too_large, verification_budget_exceeded,
  root_unavailable, missing_path, invalid_path, missing_content or
  missing_line_range when not checked. This is not the readiness block's
  index_freshness, which says whether the served index has caught up.
A structure or field that does not apply, or whose value is unknown, is
absent; no field is ever null."""


def _search_tool[ToolT: Callable[..., Any]](title: str) -> Callable[[ToolT], ToolT]:
    """Register a read-only search tool whose description ends with the hit guide."""

    def register(tool: ToolT) -> ToolT:
        description = f"{inspect.cleandoc(tool.__doc__ or '')}\n\n{_SEARCH_HIT_GUIDE}"
        return mcp.tool(title=title, annotations=_READ_ONLY, description=description)(
            tool
        )

    return register


def restrict_to_read_only_tools() -> tuple[str, ...]:
    """Withdraw every registered tool that does not declare itself read-only.

    A tool the model can see is a tool that eventually gets called, so a
    read-only launch has to remove the mutating tools from the advertised
    listing rather than let them refuse when invoked. Refusing still hands the
    model the schema of a capability it may not use.

    Which tools those are is not restated here. Every tool is registered with
    annotations that already declare whether it is read-only, so that
    declaration is the one place a tool's class is stated and this reads it.
    A second list would be a second source of truth, free to disagree with the
    annotations, and nothing would object when it did.

    Returns:
        The withdrawn tool names, in the order they were registered.
    """
    # The public listing is the protocol's own, and it is async because the
    # protocol handler is. This runs at launch, before ``mcp.run`` starts its
    # loop, so it owns the only loop in the process for the length of the call.
    listed = asyncio.run(mcp.list_tools())
    withdrawn = tuple(
        tool.name
        for tool in listed
        if not (tool.annotations and tool.annotations.read_only_hint)
    )
    for name in withdrawn:
        mcp.remove_tool(name)
    return withdrawn


def _canonical_tool_source(value: object) -> str:
    """Return one closed-set source value or raise a structured tool error."""
    try:
        return parse_source_type(value, allow_aliases=True).value
    except SourceTypeParseError as exc:
        raise ValueError(f"{exc.error_kind}: {exc}") from None


def _validated_search_result(
    result: object,
) -> SearchResults:
    """Validate one canonical search envelope without reducing its failure."""
    if not isinstance(result, dict):
        raise RuntimeError(
            "invalid_service_response: The search service returned an invalid "
            "response; expected a JSON object envelope."
        )
    # isinstance narrows the key/value types no further than dict[Unknown,
    # Unknown]; the JSON object this daemon returns is always str-keyed.
    envelope = cast("dict[str, Any]", result)
    error = envelope.get("error")
    if envelope.get("ok") is False and error in _CALLER_SEARCH_ERROR_CODES:
        message = envelope.get("message")
        if not isinstance(message, str) or not message:
            raise RuntimeError(
                "invalid_service_response: A caller search refusal omitted its message."
            )
        raise ValueError(f"{error}: {message}")
    return SearchResults.model_validate(envelope)


def _with_domain_tokens(
    query: str,
    *,
    exclude_domains: list[str] | None,
    only_domains: list[str] | None,
    include_domains: list[str] | None,
) -> str:
    """Append exclude:/only:/include: domain tokens to a query string.

    The daemon parses these inline tokens, so encoding the MCP tool's typed
    domain params this way keeps the HTTP wire shape identical to the CLI's
    without widening the transport signature.
    """
    tokens: list[str] = []
    for prefix, values in (
        ("exclude", exclude_domains),
        ("only", only_domains),
        ("include", include_domains),
    ):
        cleaned = [v.strip() for v in values or [] if v.strip()]
        if cleaned:
            tokens.append(f"{prefix}:{','.join(cleaned)}")
    if not tokens:
        return query
    return f"{query} {' '.join(tokens)}".strip()


def _require_port() -> int:
    """Return the port of a reachable, release-compatible service.

    Two preconditions for every tool call, both mapped to a single
    ``ToolError`` here so neither contract is restated per tool: the daemon
    must be reachable (a tool never falls back to a local backend), and it must
    be the same release as this client. The version travels in the discovery
    pointer this call already reads, so confirming it costs no extra round trip.

    Driving a foreign release is exactly the silent-degradation this refuses: an
    unrecognised request field is dropped rather than rejected, so a newer
    client's filters would be ignored and the answer computed against a
    different candidate set, with a 200 and no indication anything was lost.
    """
    from ..serviceclient._compat import resolve_data_plane_service

    service = resolve_data_plane_service()
    if service.port is None:
        raise ToolError(_SERVICE_DOWN_MESSAGE)
    if not service.version.is_compatible:
        raise ToolError(
            f"{service.version.error_code()}: {service.version.reason()}. "
            f"{' '.join(service.version.remediation())}"
        )
    return service.port


def _unwrap[T](result: T | None) -> T:
    """Return *result*, mapping the unreachable sentinel to the service-down error.

    The ``serviceclient`` helpers return ``None`` when the service refuses the
    connection (down between the port read and the call); that maps to the same
    single ``ToolError`` as a missing ``service.json``.
    """
    if result is None:
        raise ToolError(_SERVICE_DOWN_MESSAGE)
    return result


async def _delegate[T](call: Callable[[], T | None]) -> T:
    """Offload a blocking ``serviceclient`` call and apply the service-down map.

    The ``serviceclient`` helpers are synchronous (blocking ``urllib``); every
    MCP tool is ``async def`` serving on an event loop, so the blocking call is
    run on a worker thread via ``anyio.to_thread.run_sync``. This is transport
    offload, not business logic.
    """
    import anyio.to_thread

    result = await anyio.to_thread.run_sync(call)
    return _unwrap(result)


@_search_tool("Search vault")
async def search_vault(  # noqa: PLR0913 - MCP exposes the stable flat tool input schema.
    query: str,
    top_k: int = _DEFAULT_TOP_K,
    doc_type: str | None = None,
    feature: str | None = None,
    date: str | None = None,
    tag: str | None = None,
    intent: str | None = None,
    like_ids: list[str | int] | None = None,
    unlike_ids: list[str | int] | None = None,
    freshness_policy: FreshnessWaitPolicy = FreshnessWaitPolicy.IMMEDIATE,
    freshness_wait_seconds: FreshnessWaitSeconds | None = None,
    project_root: str | None = None,
) -> SearchResults:
    """Search the documentation vault for relevant ADRs, plans, and research.

    ``intent`` selects the ranking profile: ``orientation`` (default; surfaces
    active ADRs and grounding) or ``debugging`` (surfaces execution records and
    audits). ``doc_type`` accepts a single type or a comma-separated union
    (e.g. ``adr,plan``; ``index`` is not searchable). The inline query tokens
    ``intent:``, ``status:``, and ``type:`` are equivalent and also honored.
    Each hit's vault_record carries the document's status and
    related-document edges.
    """
    port = _require_port()
    result = await _delegate(
        partial(
            try_http_search,
            query,
            _canonical_tool_source("vault"),
            top_k,
            port,
            _resolve_project_root(project_root),
            doc_type=doc_type,
            feature=feature,
            date=date,
            tag=tag,
            intent=intent,
            like_ids=like_ids,
            unlike_ids=unlike_ids,
            freshness_policy=freshness_policy.value,
            freshness_wait_seconds=freshness_wait_seconds,
        )
    )
    return _validated_search_result(result)


@_search_tool("Search codebase")
async def search_codebase(  # noqa: PLR0913 - MCP exposes the stable flat tool input schema.
    query: str,
    top_k: int = _DEFAULT_TOP_K,
    language: str | None = None,
    path: str | None = None,
    node_type: str | None = None,
    function_name: str | None = None,
    class_name: str | None = None,
    include_paths: list[str] | None = None,
    exclude_paths: list[str] | None = None,
    dedup_locales: bool | None = None,
    prefer: str | None = None,
    exclude_domains: list[str] | None = None,
    only_domains: list[str] | None = None,
    include_domains: list[str] | None = None,
    like_ids: list[str | int] | None = None,
    unlike_ids: list[str | int] | None = None,
    freshness_policy: FreshnessWaitPolicy = FreshnessWaitPolicy.IMMEDIATE,
    freshness_wait_seconds: FreshnessWaitSeconds | None = None,
    project_root: str | None = None,
) -> SearchResults:
    """Search the source codebase for relevant functions, classes, or logic.

    Noise domains (tests, docs, locale, generated, vendored, worktree clones)
    are hidden or demoted by the project noise profile; pass ``exclude_domains``
    / ``only_domains`` to narrow further, or ``include_domains`` to re-admit a
    domain the profile filters by default. ``function_name`` and
    ``class_name`` keep hits whose enclosing_symbol has that function_path or
    class_path; ``node_type`` matches its syntax_node_type.
    """
    port = _require_port()
    # Domain filters travel as inline query tokens (exclude:/only:/include:),
    # the same wire shape the CLI uses, so the transport needs no extra params.
    full_query = _with_domain_tokens(
        query,
        exclude_domains=exclude_domains,
        only_domains=only_domains,
        include_domains=include_domains,
    )
    result = await _delegate(
        partial(
            try_http_search,
            full_query,
            _canonical_tool_source("code"),
            top_k,
            port,
            _resolve_project_root(project_root),
            language=language,
            path=path,
            node_type=node_type,
            function_name=function_name,
            class_name=class_name,
            include_paths=include_paths,
            exclude_paths=exclude_paths,
            dedup_locales=dedup_locales,
            prefer=prefer,
            like_ids=like_ids,
            unlike_ids=unlike_ids,
            freshness_policy=freshness_policy.value,
            freshness_wait_seconds=freshness_wait_seconds,
        )
    )
    return _validated_search_result(result)


@_search_tool("Search documents")
async def search_documents(  # noqa: PLR0913 - MCP exposes the stable flat tool input schema.
    query: str,
    top_k: int = _DEFAULT_TOP_K,
    source_path: str | None = None,
    extractor_id: str | None = None,
    extractor_version: str | None = None,
    locator_kind: str | None = None,
    extractor_prefix: str | None = None,
    metadata_filters: dict[str, list[str]] | None = None,
    freshness_policy: FreshnessWaitPolicy = FreshnessWaitPolicy.IMMEDIATE,
    freshness_wait_seconds: FreshnessWaitSeconds | None = None,
    project_root: str | None = None,
) -> SearchResults:
    """Search independently indexed extracted-document content.

    extractor_id and locator_kind accept a comma-separated any-of list.
    extractor_prefix keeps every extractor id equal to a dotted prefix or
    below it (a.b matches a.b.c, not a.bc). metadata_filters maps a metadata
    key the project declares filterable to the values any of which must match.
    An undeclared key is refused with unknown_filter_key.
    """
    port = _require_port()
    result = await _delegate(
        partial(
            try_http_search,
            query,
            _canonical_tool_source("document"),
            top_k,
            port,
            _resolve_project_root(project_root),
            freshness_policy=freshness_policy.value,
            freshness_wait_seconds=freshness_wait_seconds,
            document_filters=DocumentSearchFilters(
                source_path=source_path,
                extractor_id=extractor_id,
                extractor_version=extractor_version,
                locator_kind=locator_kind,
                extractor_prefix=extractor_prefix,
                metadata_filters=metadata_filters,
            ),
        )
    )
    return _validated_search_result(result)


@_search_tool("Search all index domains")
async def search_combined(  # noqa: PLR0913 - MCP exposes each owned filter explicitly.
    query: str,
    top_k: int = _DEFAULT_TOP_K,
    language: str | None = None,
    path: str | None = None,
    node_type: str | None = None,
    function_name: str | None = None,
    class_name: str | None = None,
    include_paths: list[str] | None = None,
    exclude_paths: list[str] | None = None,
    dedup_locales: bool | None = None,
    prefer: str | None = None,
    exclude_domains: list[str] | None = None,
    only_domains: list[str] | None = None,
    include_domains: list[str] | None = None,
    doc_type: str | None = None,
    feature: str | None = None,
    date: str | None = None,
    tag: str | None = None,
    intent: str | None = None,
    source_path: str | None = None,
    extractor_id: str | None = None,
    extractor_version: str | None = None,
    locator_kind: str | None = None,
    extractor_prefix: str | None = None,
    metadata_filters: dict[str, list[str]] | None = None,
    freshness_policy: FreshnessWaitPolicy = FreshnessWaitPolicy.IMMEDIATE,
    freshness_wait_seconds: FreshnessWaitSeconds | None = None,
    project_root: str | None = None,
    include_documents: bool = False,
) -> SearchResults:
    """Search relevant ADRs and code together for project orientation by default.

    Set include_documents=true to search all vault, code, and document domains.
    doc_type (or inline type:plan) overrides the ADR default; language and path
    filters narrow code. Read each hit's source, and a vault hit's
    vault_record.doc_type, to verify its kind.
    Partial outcomes retain failures for every requested domain.
    """
    port = _require_port()
    result = await _delegate(
        partial(
            try_http_search,
            _with_domain_tokens(
                query,
                exclude_domains=exclude_domains,
                only_domains=only_domains,
                include_domains=include_domains,
            ),
            _canonical_tool_source("combined"),
            top_k,
            port,
            _resolve_project_root(project_root),
            include_documents=include_documents,
            freshness_policy=freshness_policy.value,
            freshness_wait_seconds=freshness_wait_seconds,
            language=language,
            path=path,
            node_type=node_type,
            function_name=function_name,
            class_name=class_name,
            include_paths=include_paths,
            exclude_paths=exclude_paths,
            dedup_locales=dedup_locales,
            prefer=prefer,
            doc_type=doc_type,
            feature=feature,
            date=date,
            tag=tag,
            intent=intent,
            document_filters=DocumentSearchFilters(
                source_path=source_path,
                extractor_id=extractor_id,
                extractor_version=extractor_version,
                locator_kind=locator_kind,
                extractor_prefix=extractor_prefix,
                metadata_filters=metadata_filters,
            ),
        )
    )
    return _validated_search_result(result)


@mcp.tool(title="Get code file", annotations=_READ_ONLY)
async def get_code_file(
    path: str,
    project_root: str | None = None,
) -> str:
    """Retrieve the full content of a source file by path.

    Only files the code index admits are returned. Hidden paths, ignored
    paths, and non-source files are refused with "access denied".
    """
    port = _require_port()
    res = await _delegate(
        partial(
            _try_http_code_file,
            path,
            _resolve_project_root(project_root),
            port,
        )
    )
    if "content" in res:
        return str(res["content"])
    if "error" in res:
        raise ValueError(str(res["error"]))
    return ""


@mcp.tool(title="Reindex vault", annotations=_INDEX_REFRESH)
async def reindex_vault(
    project_root: str | None = None,
) -> dict[str, Any]:
    """Re-index vault documentation incrementally.

    On a vault that was never indexed this runs its first full build, which
    deletes nothing: there is no publication for an incremental update to
    reconcile against.
    """
    return await _reindex_source("vault", project_root)


@mcp.tool(title="Reindex codebase", annotations=_INDEX_REFRESH)
async def reindex_codebase(
    project_root: str | None = None,
) -> dict[str, Any]:
    """Re-index the source codebase incrementally.

    On a codebase that was never indexed this runs its first full build,
    which deletes nothing: there is no publication for an incremental update
    to reconcile against.
    """
    return await _reindex_source("code", project_root)


async def _reindex_source(
    source: object,
    project_root: str | None,
) -> dict[str, Any]:
    """Delegate one canonical incremental reindex without local fallback."""
    port = _require_port()
    result = await _delegate(
        partial(
            _try_http_reindex,
            _canonical_tool_source(source),
            False,
            port,
            _resolve_project_root(project_root),
            authority=RunAuthority.PUBLICATION,
            initiator_kind="mcp",
        )
    )
    if result.get("ok") is False and result.get("partial") is not True:
        error = str(result.get("error") or "reindex_failed")
        message = str(result.get("message") or "The reindex request failed.")
        raise RuntimeError(f"{error}: {message}")
    return result


@mcp.tool(title="Reindex documents", annotations=_INDEX_REFRESH)
async def reindex_documents(
    project_root: str | None = None,
) -> dict[str, Any]:
    """Incrementally re-index extracted documents.

    On documents that were never indexed this runs their first full build,
    which deletes nothing: there is no publication for an incremental update
    to reconcile against.
    """
    return await _reindex_source("document", project_root)


@mcp.tool(title="Reindex all index domains", annotations=_INDEX_REFRESH)
async def reindex_all(
    project_root: str | None = None,
) -> dict[str, Any]:
    """Incrementally re-index vault, code, and document domains.

    Each domain is admitted on its own: one that was never indexed runs its
    first full build, which deletes nothing, while the others update
    incrementally.
    """
    return await _reindex_source("combined", project_root)


@mcp.tool(title="Get index status", annotations=_READ_ONLY)
async def get_index_status(
    project_root: str | None = None,
) -> ServiceStateReport:
    """Return the root's index state and the service that serves it.

    The index section carries counts, generations and degraded domains. The
    installation section says what the running service is and whether it can
    run inference; the root features say whether preprocessing hooks run and
    whether the file watcher follows this root.
    """
    port = _require_port()
    args: dict[str, object] = {"project_root": _resolve_project_root(project_root)}
    result = await _delegate(
        partial(
            _try_http_admin,
            "get_service_state",
            args,
            port,
        )
    )
    report = parse_report(ServiceStateReport, result)
    if report is None:
        detail = result.get("message")
        raise ToolError(
            "the service state could not be read"
            + (f": {detail}" if isinstance(detail, str) and detail else "")
        )
    return report


async def _clean_source(
    source: object,
    project_root: str | None,
) -> dict[str, Any]:
    """Delegate one targeted clean and return the service's outcome unchanged.

    A clean that failed in every domain is still the service's structured
    answer: each domain carries its typed refusal kind, detail and
    remediation, and an exception string would keep none of them.
    """
    port = _require_port()
    return await _delegate(
        partial(
            _try_http_clean,
            _canonical_tool_source(source),
            port,
            _resolve_project_root(project_root),
        )
    )


@mcp.tool(title="Clean document index", annotations=_CLEAN)
async def clean_documents(
    project_root: str | None = None,
) -> dict[str, Any]:
    """Delete only independently indexed extracted-document content."""
    return await _clean_source("document", project_root)


@mcp.tool(title="Clean all index domains", annotations=_CLEAN)
async def clean_all(
    project_root: str | None = None,
) -> dict[str, Any]:
    """Delete vault, code, and document content with per-domain outcomes."""
    return await _clean_source("combined", project_root)
