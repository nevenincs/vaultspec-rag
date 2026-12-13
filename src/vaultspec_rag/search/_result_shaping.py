"""Pure result-shaping helpers for the search pipeline.

Module-level, side-effect-free transforms extracted from ``_searcher`` so the
orchestration class stays focused on the stateful pipeline (GPU lock, reranker,
graph cache). Everything here maps raw store rows to ``SearchResult`` objects,
renders display locators, joins vault paths, groups chunks, merges domain
tokens, and records phase timings - none of it touches the GPU, the store, or
searcher state.
"""

from __future__ import annotations

import fnmatch
import time
from typing import TYPE_CHECKING, cast

from .._store_models import DocumentLocator, DocumentMetadata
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
        ParsedQuery,
        ResultPassage,
        SearchResult,
    )

    type CombinedSearchResult = SearchResult | DocumentSearchResult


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


def format_locator(payload: dict[str, object]) -> str | None:
    """Render a preprocess result's split locator into a readable string (#185).

    Combines the ``locator_kind`` with whichever of ``locator_value_int`` /
    ``locator_value_str`` is present, e.g. ``"page 12"`` or ``"sheet Summary"``.
    Returns ``None`` for ordinary code chunks (no locator kind).
    """
    kind = payload.get("locator_kind")
    if not isinstance(kind, str) or not kind:
        return None
    value = locator_component(payload, "locator_value_int", "locator_value_str")
    if value is None:
        return kind
    end = locator_component(payload, "locator_end_int", "locator_end_str")
    if end is not None:
        return f"{kind} {value}-{end}"
    return f"{kind} {value}"


def locator_component(
    payload: dict[str, object], int_key: str, str_key: str
) -> str | None:
    """Return the int or str locator component as a display string, or None."""
    value_int = payload.get(int_key)
    if isinstance(value_int, int) and not isinstance(value_int, bool):
        return str(value_int)
    value_str = payload.get(str_key)
    if isinstance(value_str, str) and value_str:
        return value_str
    return None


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
    a snippet chosen from the best chunk alone misses it. Order follows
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
    """Make *passage* the result's snippet, span and section."""
    result.snippet = passage.text
    result.line_start = passage.line_start
    result.line_end = passage.line_end
    result.section = passage.section or None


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
    is a lesser snippet, not a failure.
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


def map_codebase_results(
    raw_results: list[dict[str, object]],
) -> list[SearchResult]:
    from ._models import SearchResult

    results: list[SearchResult] = []
    for r in raw_results:
        raw_score = r.get("_relevance_score", 0.0)
        score = float(raw_score) if isinstance(raw_score, (int, float)) else 0.0
        r_id = str(r["id"])
        r_path = str(r["path"])
        content = str(r.get("content", ""))
        snippet = content[:200].strip()
        language = str(r.get("language", ""))
        line_start = r.get("line_start")
        line_end = r.get("line_end")
        node_type = r.get("node_type")
        function_name = r.get("function_name")
        class_name = r.get("class_name")
        module_path = r.get("module_path")
        signature = r.get("signature")
        part = r.get("part")
        part_count = r.get("part_count")
        previous_part = r.get("previous_part")
        next_part = r.get("next_part")
        source_path = r.get("source_path")
        preprocessor_id = r.get("preprocessor_id")
        anchor = r.get("anchor")
        results.append(
            SearchResult(
                id=r_id,
                path=r_path,
                title=r_path,
                score=score,
                snippet=snippet,
                content=content,
                source="codebase",
                language=language,
                line_start=int(line_start) if isinstance(line_start, int) else None,
                line_end=int(line_end) if isinstance(line_end, int) else None,
                node_type=str(node_type) if node_type is not None else None,
                function_name=(
                    str(function_name) if function_name is not None else None
                ),
                class_name=str(class_name) if class_name is not None else None,
                module_path=str(module_path) if module_path is not None else None,
                signature=str(signature) if signature is not None else None,
                part=part if isinstance(part, int) else None,
                part_count=part_count if isinstance(part_count, int) else None,
                previous_part=(
                    str(previous_part) if previous_part is not None else None
                ),
                next_part=str(next_part) if next_part is not None else None,
                source_path=str(source_path) if source_path is not None else None,
                preprocessor_id=(
                    str(preprocessor_id) if preprocessor_id is not None else None
                ),
                anchor=str(anchor) if anchor is not None else None,
                locator=format_locator(r),
                rerank_text=content or None,
            ),
        )
    return results


def map_document_results(
    raw_results: list[dict[str, object]],
) -> list[DocumentSearchResult]:
    """Shape independent document rows without collapsing native metadata."""
    from ._models import DocumentSearchResult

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
        locator = _document_locator(row)
        results.append(
            DocumentSearchResult(
                id=str(row.get("id", "")),
                path=source_path,
                title=str(row.get("title") or source_path),
                score=score,
                snippet=content[:200].strip(),
                content=content,
                section=(
                    str(row["section"]) if row.get("section") is not None else None
                ),
                anchor=(str(row["anchor"]) if row.get("anchor") is not None else None),
                locator=locator,
                document_metadata=DocumentMetadata.from_mapping(document_metadata),
                unit_metadata=DocumentMetadata.from_mapping(unit_metadata),
                extractor_id=(
                    str(row["extractor_id"])
                    if row.get("extractor_id") is not None
                    else None
                ),
                extractor_version=(
                    str(row["extractor_version"])
                    if row.get("extractor_version") is not None
                    else None
                ),
                rerank_text=content or None,
            )
        )
    return results


def _document_locator(row: dict[str, object]) -> DocumentLocator | None:
    """Materialize a valid native document locator from split payload fields."""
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
    return DocumentLocator(kind, value, end)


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
            result.path,
            result.id,
        ),
    )[: max(0, top_k)]


def apply_prefer_nudge(results: list[SearchResult], prefer: str | None) -> None:
    if prefer not in PREFER_CATEGORIES:
        return
    for r in results:
        category = _classify_chunk_type(r.path)
        if category == prefer:
            r.score += PREFER_SCORE_NUDGE
        else:
            r.score -= PREFER_SCORE_NUDGE
    results.sort(key=lambda r: r.score, reverse=True)
