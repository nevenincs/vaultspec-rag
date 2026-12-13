"""Pure result-shaping helpers for the search pipeline.

Module-level, side-effect-free transforms extracted from ``_searcher`` so the
orchestration class stays focused on the stateful pipeline (GPU lock, reranker,
graph cache). Everything here maps raw store rows to ``SearchResult`` objects
(reading the stored code labels into their named structures), joins vault
paths, groups chunks, merges domain tokens, and records phase timings - none
of it touches the GPU, the store, or searcher state.
"""

from __future__ import annotations

import fnmatch
import time
from typing import TYPE_CHECKING, cast

from .._store_models import DocumentMetadata
from ._postprocess import (
    PREFER_CATEGORIES,
    PREFER_SCORE_NUDGE,
    _classify_chunk_type,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from .._store_models import DocumentLocatorKind
    from ._models import (
        DocumentSearchResult,
        EnclosingSymbol,
        LineRange,
        NativeLocator,
        ParsedQuery,
        PreprocessedSource,
        ResultPassage,
        SearchResult,
        SplitDefinition,
        SymbolKind,
    )

    type CombinedSearchResult = SearchResult | DocumentSearchResult


def join_doc_path(docs_prefix: str, stored_path: str) -> str:
    """Return a vault doc's path relative to the project root.

    Vault chunks store their path relative to the docs directory
    (e.g. ``research/foo.md``); prepending the docs prefix
    (``.vault``) yields a path that resolves from the project root the
    same way code-result paths do. Idempotent if the prefix is already
    present.
    """
    if not docs_prefix:
        return stored_path
    normalised = stored_path.replace("\\", "/")
    prefix = docs_prefix.replace("\\", "/").rstrip("/")
    if normalised == prefix or normalised.startswith(prefix + "/"):
        return normalised
    return f"{prefix}/{normalised}"


def merge_domain_tokens(
    parsed: ParsedQuery, key: str, explicit: list[str] | None
) -> list[str] | None:
    """Union explicit domain kwargs with comma-split inline query tokens.

    The inline ``exclude:``/``only:``/``include:`` tokens are stored on
    ``parsed.filters`` as comma-joined strings; an explicit kwarg (from the api
    or MCP surface) adds to them. Returns ``None`` when neither is present so
    the policy resolver leaves that axis untouched.
    """
    merged = list(explicit or [])
    token = parsed.filters.get(key)
    if token:
        merged.extend(part for part in token.split(",") if part)
    return merged or None


def group_chunks_by_document(results: list[SearchResult]) -> list[SearchResult]:
    """Collapse chunk-level vault hits to one result per document.

    The vault collection stores one point per document chunk, so a
    single document can occupy several candidate slots. The
    best-scoring chunk represents its document and the rest drop, but
    the runner-up chunk's passages join the representative's: a
    document's answer sits in its second-best chunk often enough that
    a preview chosen from the best chunk alone misses it. Order follows
    the surviving scores, descending.
    """
    ranked = sorted(results, key=lambda r: r.score, reverse=True)
    best: dict[str, SearchResult] = {}
    widened: set[str] = set()
    for result in ranked:
        current = best.get(result.id)
        if current is None:
            best[result.id] = result
        elif result.id not in widened:
            widened.add(result.id)
            current.passages = (*current.passages, *result.passages)
    return sorted(best.values(), key=lambda r: r.score, reverse=True)


def vault_row_passages(
    row: dict[str, object], content: str
) -> tuple[ResultPassage, ...]:
    """Read a vault row's stored passages as text with their file lines.

    Rows written before passages were stored carry none, and any entry
    whose offsets do not fall inside *content* is skipped rather than
    shown as the wrong text.
    """
    from ._models import ResultPassage

    raw = row.get("passages")
    if not isinstance(raw, list):
        return ()
    passages: list[ResultPassage] = []
    for entry in cast("list[object]", raw):
        if not isinstance(entry, dict):
            continue
        fields = cast("dict[str, object]", entry)
        start, end = fields.get("start"), fields.get("end")
        line_start, line_end = fields.get("line_start"), fields.get("line_end")
        section = fields.get("section")
        if not (
            isinstance(start, int)
            and isinstance(end, int)
            and isinstance(line_start, int)
            and isinstance(line_end, int)
            and isinstance(section, str)
            and 0 <= start < end <= len(content)
        ):
            continue
        passages.append(
            ResultPassage(content[start:end], line_start, line_end, section)
        )
    return tuple(passages)


#: Bounds the passages scored for one result: its winning chunk's come first,
#: so the bound only ever trims the tail of its runner-up chunk's.
MAX_PASSAGES_PER_RESULT = 12

#: Bounds the (query, passage) pairs one results page scores. Scoring costs
#: about as much per token as the chunk rerank, and a full ten-result page
#: offers around a hundred passages; the budget is spent in rank order, where
#: the answer almost always is, and results past it keep their first passage.
PASSAGE_PAIRS_PER_PAGE = 48


def passage_pairs(
    query: str, results: list[SearchResult]
) -> tuple[list[tuple[str, str]], list[tuple[SearchResult, ResultPassage]]]:
    """Choose the (query, passage) pairs a page scores, and whose each one is.

    A result with several candidates enters scoring whole, in rank order,
    while the page budget can take all of them; once a result would overrun
    it, no later result is scored, so the budget never splits one result's
    candidates. The results themselves are left untouched.
    """
    pairs: list[tuple[str, str]] = []
    owners: list[tuple[SearchResult, ResultPassage]] = []
    budget = PASSAGE_PAIRS_PER_PAGE
    for result in results:
        candidates = result.passages[:MAX_PASSAGES_PER_RESULT]
        if len(candidates) < 2:
            continue
        if len(candidates) > budget:
            budget = 0
            continue
        budget -= len(candidates)
        for passage in candidates:
            pairs.append((query, passage.text))
            owners.append((result, passage))
    return pairs, owners


def show_passage(result: SearchResult, passage: ResultPassage) -> None:
    """Make *passage* the result's preview excerpt, line span and section."""
    result.text.preview_excerpt = passage.text
    result.location.line_start = passage.line_start
    result.location.line_end = passage.line_end
    result.location.section = passage.section or None


def select_passages(
    query: str,
    results: list[SearchResult],
    score: Callable[[list[tuple[str, str]]], list[float] | None] | None,
) -> None:
    """Show each result the passage that best answers *query*.

    Every result first shows its leading candidate. The page's candidate
    passages, chosen and bounded by :func:`passage_pairs`, are then scored by
    *score* in one batched forward; a result with a single candidate needs no
    scoring. With no scorer (the reranker is disabled) each result keeps its
    first passage, and so does every result when the scorer returns ``None``
    because it could not run: the page is already ranked, and a first passage
    is a lesser preview, not a failure.
    """
    for result in results:
        if result.passages:
            show_passage(result, result.passages[0])
    pairs, owners = passage_pairs(query, results)
    scores = score(pairs) if pairs and score is not None else None
    if scores is None:
        return
    best: dict[int, tuple[float, SearchResult, ResultPassage]] = {}
    for (result, passage), passage_score in zip(owners, scores, strict=True):
        current = best.get(id(result))
        if current is None or passage_score > current[0]:
            best[id(result)] = (passage_score, result, passage)
    for _score, result, passage in best.values():
        show_passage(result, passage)


#: The phase keys a search publishes on its timings channel.
#:
#: Each was written as a literal at every site that recorded it and again at
#: every site that read it back to sum a total - seven keys across twenty-three
#: spellings, three of them recorded from three different searches. A key is a
#: wire name: renaming one recording site and not its reader does not raise, it
#: drops that phase out of the total and reports a smaller number than the work
#: took. Naming them makes the pairing something the reader can follow and the
#: type checker can catch.
#: Recorded by assigning into the timings mapping rather than through
#: ``record_seconds``, which is why the first pass over this vocabulary missed
#: them: a subscript store is not a call, and the guard was only reading calls.
#: Two of them cross a module boundary - the searcher writes, the search route
#: reads - and two more are written by ``api`` and read by that same route.
PHASE_EMBEDDING = "embedding_seconds"
PHASE_POSTPROCESS = "postprocess_seconds"
PHASE_MODEL_LOAD = "model_load_seconds"
PHASE_PROJECT_LEASE = "project_lease_seconds"

PHASE_QDRANT = "qdrant_seconds"
PHASE_RESULT_MAPPING = "result_mapping_seconds"
PHASE_RERANK = "rerank_seconds"
PHASE_PASSAGE = "passage_seconds"
PHASE_GRAPH_RERANK = "graph_rerank_seconds"
PHASE_DEDUP = "dedup_seconds"
PHASE_DEMOTE = "demote_seconds"
PHASE_PREFER = "prefer_seconds"


def record_seconds(
    timings: dict[str, float] | None,
    key: str,
    started: float,
) -> None:
    if timings is not None:
        timings[key] = time.perf_counter() - started


def add_seconds(
    timings: dict[str, float] | None,
    key: str,
    seconds: float,
) -> None:
    if timings is not None:
        timings[key] = timings.get(key, 0.0) + seconds


_GLOB_METACHARACTERS = ("*", "?", "[")


def expand_path_pattern(pattern: str) -> tuple[str, ...]:
    """Return the ``fnmatch`` patterns one supplied path pattern stands for.

    A pattern carrying glob metacharacters is its own single pattern. A plain
    one names a location, and matches that path and everything beneath it -
    ``src/api.py`` still selects only that file, while ``src`` and ``src/``
    both select the subtree. Without the subtree reading, the paths an operator
    naturally types match nothing at all: a directory is never itself an
    indexed path, so the filter silently emptied the result set instead of
    narrowing it.
    """
    if any(char in pattern for char in _GLOB_METACHARACTERS):
        return (pattern,)
    trimmed = pattern.rstrip("/")
    if not trimmed:
        return ("*",)
    return (trimmed, f"{trimmed}/*")


def path_matches_any(path_value: str, patterns: list[str]) -> bool:
    """Report whether *path_value* satisfies at least one supplied pattern."""
    return any(
        fnmatch.fnmatch(path_value, expanded)
        for pattern in patterns
        for expanded in expand_path_pattern(pattern)
    )


def resolve_path_scope(
    indexed_paths: Iterable[str],
    include_norm: list[str],
    exclude_norm: list[str],
) -> tuple[tuple[str, ...] | None, tuple[str, ...]]:
    """Resolve path patterns to the indexed paths a store query may keep.

    Returns ``(within, outside)``: keep only paths in ``within`` when it is
    not ``None``, and drop paths in ``outside``. The patterns are read exactly
    as :func:`path_matches_any` reads them, so a store query narrowed this way
    selects the same population as filtering its rows afterwards. Whichever of
    the scope and its complement is smaller is the one returned, which keeps a
    broad scope from becoming a filter that lists nearly every path.
    """
    paths = tuple(dict.fromkeys(indexed_paths))
    excluded = {path for path in paths if path_matches_any(path, exclude_norm)}
    if not include_norm:
        return None, tuple(path for path in paths if path in excluded)
    within = tuple(
        path
        for path in paths
        if path not in excluded and path_matches_any(path, include_norm)
    )
    if len(within) <= len(paths) - len(within):
        return within, ()
    kept = set(within)
    return None, tuple(path for path in paths if path not in kept)


def filter_raw_codebase_results(
    raw_results: list[dict[str, object]],
    include_norm: list[str],
    exclude_norm: list[str],
) -> list[dict[str, object]]:
    if not include_norm and not exclude_norm:
        return raw_results
    filtered: list[dict[str, object]] = []
    for r in raw_results:
        path_value = str(r.get("path", ""))
        if include_norm and not path_matches_any(path_value, include_norm):
            continue
        if exclude_norm and path_matches_any(path_value, exclude_norm):
            continue
        filtered.append(r)
    return filtered


#: Characters of a codebase or document chunk shown as its preview excerpt.
PREVIEW_EXCERPT_CHARS = 200


def _optional_text(row: dict[str, object], key: str) -> str | None:
    """Return a payload string, treating an empty one as absent."""
    value = row.get(key)
    if value is None:
        return None
    text = str(value)
    return text or None


def _optional_int(row: dict[str, object], key: str) -> int | None:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _line_range(span: str | None) -> LineRange | None:
    """Read a stored ``"start-end"`` line span; ``None`` when unreadable."""
    from ._models import LineRange

    if span is None:
        return None
    start, separator, end = span.partition("-")
    if not separator or not start.isdigit() or not end.isdigit():
        return None
    return LineRange(line_start=int(start), line_end=int(end))


def symbol_kind(
    class_path: str | None, function_path: str | None, syntax_node_type: str | None
) -> SymbolKind:
    """Name what a chunk belongs to from its stored class and function paths.

    A function path holding a dot is a function defined inside another
    function; a single function is a method when a class encloses it. A
    definition with neither path that still has a node type is a namespace,
    whose name the module path already carries.
    """
    if function_path:
        if "." in function_path:
            return "nested_function"
        return "method" if class_path else "function"
    if class_path:
        return "class"
    return "namespace" if syntax_node_type else "module"


def qualified_name(
    module: str | None, class_path: str | None, function_path: str | None
) -> str:
    """Join a chunk's module, class path and function path into one name.

    A module spelled as a path (``src/app/page``) is set off from the symbol
    path with ``:``, so the slash-separated part never reads as a symbol.
    """
    symbol = ".".join(part for part in (class_path, function_path) if part)
    if not module:
        return symbol
    if not symbol:
        return module
    return f"{module}{':' if '/' in module else '.'}{symbol}"


def _enclosing_symbol(row: dict[str, object]) -> EnclosingSymbol | None:
    from ._models import EnclosingSymbol

    module = _optional_text(row, "module_path")
    class_path = _optional_text(row, "class_name")
    function_path = _optional_text(row, "function_name")
    syntax_node_type = _optional_text(row, "node_type")
    if not (module or class_path or function_path):
        return None
    return EnclosingSymbol(
        kind=symbol_kind(class_path, function_path, syntax_node_type),
        qualified_name=qualified_name(module, class_path, function_path),
        module=module,
        class_path=class_path,
        function_path=function_path,
        syntax_node_type=syntax_node_type,
    )


def _split_definition(row: dict[str, object]) -> SplitDefinition | None:
    from ._models import SplitDefinition

    part = _optional_int(row, "part")
    signature = _optional_text(row, "signature")
    if part is None and signature is None:
        return None
    return SplitDefinition(
        part=part,
        part_count=_optional_int(row, "part_count"),
        definition_signature=signature,
        previous_part_lines=_line_range(_optional_text(row, "previous_part")),
        next_part_lines=_line_range(_optional_text(row, "next_part")),
    )


def _preprocessed_source(row: dict[str, object]) -> PreprocessedSource | None:
    from ._models import PreprocessedSource

    original_path = _optional_text(row, "source_path")
    if original_path is None:
        return None
    return PreprocessedSource(
        original_path=original_path,
        preprocessor_id=_optional_text(row, "preprocessor_id"),
    )


def map_codebase_results(
    raw_results: list[dict[str, object]],
) -> list[SearchResult]:
    """Shape codebase rows, reading their stored labels into named structures."""
    from ._models import ResultLocation, ResultText, SearchResult

    results: list[SearchResult] = []
    for r in raw_results:
        raw_score = r.get("_relevance_score", 0.0)
        score = float(raw_score) if isinstance(raw_score, (int, float)) else 0.0
        r_path = str(r["path"])
        content = str(r.get("content", ""))
        results.append(
            SearchResult(
                id=str(r["id"]),
                title=r_path,
                score=score,
                source="codebase",
                location=ResultLocation(
                    path=r_path,
                    line_start=_optional_int(r, "line_start"),
                    line_end=_optional_int(r, "line_end"),
                    language=_optional_text(r, "language"),
                    anchor=_optional_text(r, "anchor"),
                    native_locator=native_locator(r),
                ),
                text=ResultText(
                    preview_excerpt=content[:PREVIEW_EXCERPT_CHARS].strip(),
                    indexed_chunk_text=content,
                ),
                enclosing_symbol=_enclosing_symbol(r),
                split_definition=_split_definition(r),
                preprocessed_source=_preprocessed_source(r),
                rerank_text=content or None,
            ),
        )
    return results


def map_document_results(
    raw_results: list[dict[str, object]],
) -> list[DocumentSearchResult]:
    """Shape independent document rows without collapsing native metadata."""
    from ._models import (
        DocumentExtraction,
        DocumentSearchResult,
        ResultLocation,
        ResultText,
    )

    results: list[DocumentSearchResult] = []
    for row in raw_results:
        content = str(row.get("content", ""))
        source_path = str(row.get("source_path", ""))
        raw_score = row.get("_relevance_score", 0.0)
        score = float(raw_score) if isinstance(raw_score, (int, float)) else 0.0
        raw_document_metadata = row.get("document_metadata", {})
        raw_unit_metadata = row.get("unit_metadata", {})
        if not isinstance(raw_document_metadata, dict) or not isinstance(
            raw_unit_metadata, dict
        ):
            continue
        document_metadata = cast("dict[str, object]", raw_document_metadata)
        unit_metadata = cast("dict[str, object]", raw_unit_metadata)
        results.append(
            DocumentSearchResult(
                id=str(row.get("id", "")),
                title=str(row.get("title") or source_path),
                score=score,
                location=ResultLocation(
                    path=source_path,
                    section=_optional_text(row, "section"),
                    anchor=_optional_text(row, "anchor"),
                    native_locator=native_locator(row),
                ),
                text=ResultText(
                    preview_excerpt=content[:PREVIEW_EXCERPT_CHARS].strip(),
                    indexed_chunk_text=content,
                ),
                extraction=DocumentExtraction(
                    extractor_id=_optional_text(row, "extractor_id"),
                    extractor_version=_optional_text(row, "extractor_version"),
                    document_metadata=DocumentMetadata.from_mapping(
                        document_metadata
                    ).materialize(),
                    unit_metadata=DocumentMetadata.from_mapping(
                        unit_metadata
                    ).materialize(),
                ),
                rerank_text=content or None,
            )
        )
    return results


# The admissible native locator kinds, mapped to themselves so a raw payload
# string resolves to the typed kind without an unchecked cast. This is the
# single source of truth for the set; the type alias and this table are
# checked against each other by the type checker.
_LOCATOR_KINDS: dict[str, DocumentLocatorKind] = {
    "byte": "byte",
    "page": "page",
    "sheet": "sheet",
    "line": "line",
    "char": "char",
    "none": "none",
}


def native_locator(row: dict[str, object]) -> NativeLocator | None:
    """Read a row's split native locator fields into one locator, if valid."""
    from ._models import NativeLocator

    raw_kind = row.get("locator_kind")
    kind = _LOCATOR_KINDS.get(raw_kind) if isinstance(raw_kind, str) else None
    if kind is None:
        return None
    value: object = row.get("locator_value_int")
    if isinstance(value, bool) or not isinstance(value, int):
        value = row.get("locator_value_str")
    if isinstance(value, bool) or not isinstance(value, (int, str)) or value == "":
        return None
    end: object = row.get("locator_end_int")
    if isinstance(end, bool) or not isinstance(end, int):
        end = row.get("locator_end_str")
    if isinstance(end, bool) or not isinstance(end, (int, str)) or end == "":
        end = None
    return NativeLocator(kind=kind, value=value, end=end)


def select_combined_results(
    candidates: list[CombinedSearchResult],
    top_k: int,
) -> list[CombinedSearchResult]:
    """Apply the stable cross-domain tie-break and final top-k boundary."""
    source_order = {"vault": 0, "codebase": 1, "document": 2}
    return sorted(
        candidates,
        key=lambda result: (
            -result.score,
            source_order[result.source],
            result.location.path,
            result.id,
        ),
    )[: max(0, top_k)]


def apply_prefer_nudge(results: list[SearchResult], prefer: str | None) -> None:
    if prefer not in PREFER_CATEGORIES:
        return
    for r in results:
        category = _classify_chunk_type(r.location.path)
        if category == prefer:
            r.score += PREFER_SCORE_NUDGE
        else:
            r.score -= PREFER_SCORE_NUDGE
    results.sort(key=lambda r: r.score, reverse=True)
