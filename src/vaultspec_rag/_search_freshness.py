"""Bounded checks of delivered hits against canonical file evidence on disk."""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from ._publication_state import acquire_publication_snapshot
from ._source_types import IndexSource, PublicSourceType
from .indexer._file_state import validate_rel_path
from .indexer._source_file import open_source_file, source_file_stat
from .indexer._vault_identity import vault_document_id, vault_relative_path

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from ._publication_state import PublicationSnapshot
    from .search._models import DocumentSearchResult, SearchResult

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_CHECK_SECONDS = 0.1

type _FileFailure = tuple[Literal["current", "stale", "unverifiable"], str | None]


@dataclass(frozen=True, slots=True)
class DriftedFile:
    """A confirmed disk difference relative to one published file identity."""

    source: IndexSource
    path: str
    reason: str


def capture_hit_publications(
    root: Path, sources: tuple[IndexSource, ...]
) -> dict[IndexSource, PublicationSnapshot]:
    """Capture proof fences before retrieval; unavailable evidence stays unknown."""
    snapshots: dict[IndexSource, PublicationSnapshot] = {}
    for source in sources:
        try:
            snapshots[source] = acquire_publication_snapshot(
                root, PublicSourceType(source)
            )
        except Exception:
            # A failed optional read cannot make an otherwise usable hit fail.
            continue
    return snapshots


def hit_source(result: SearchResult | DocumentSearchResult) -> IndexSource:
    """Name the index a hit was served from."""
    return "code" if result.source == "codebase" else result.source


def hit_file_path(result: SearchResult | DocumentSearchResult) -> str:
    """Name the file whose content a hit was indexed from.

    A preprocessed codebase hit was indexed from its original file, not from
    the text a hook derived from it.
    """
    if result.source != "document" and result.preprocessed_source is not None:
        return result.preprocessed_source.original_path
    return result.location.path


def _line_range(result: SearchResult | DocumentSearchResult) -> tuple[int, int] | None:
    if result.source != "document" and result.preprocessed_source is not None:
        return None
    line_start = result.location.line_start
    line_end = result.location.line_end
    if (
        isinstance(line_start, int)
        and not isinstance(line_start, bool)
        and isinstance(line_end, int)
        and not isinstance(line_end, bool)
    ):
        return line_start, line_end
    return None


def _indexed_text(result: SearchResult | DocumentSearchResult) -> str:
    if result.source == "vault" and result.passages:
        return result.text.preview_excerpt
    return result.text.indexed_chunk_text


def _identity(path: Path, root: Path, source: IndexSource, data: bytes) -> str:
    if source == "vault":
        from .indexer._vault_fingerprint import fingerprint_bytes

        return fingerprint_bytes(path, root, data)
    return hashlib.blake2b(data).hexdigest()


def _matches(source: IndexSource, expected: str, current: str) -> bool:
    if source == "vault":
        from .indexer._vault_fingerprint import VaultDelta, classify

        return classify(expected, current) is VaultDelta.UNCHANGED
    return expected == current


def _stable_stat(observed: os.stat_result) -> tuple[int, ...]:
    return (
        observed.st_dev,
        observed.st_ino,
        observed.st_size,
        observed.st_mtime_ns,
        observed.st_ctime_ns,
    )


def _size_failure(size: int, budget: int) -> _FileFailure | None:
    if size > MAX_FILE_BYTES:
        return "unverifiable", "file_too_large"
    if size > budget:
        return "unverifiable", "verification_budget_exceeded"
    return None


def _read_file(
    path: Path,
    root: Path,
    budget: int,
) -> tuple[bytes | None, _FileFailure | None, int]:
    consumed = 0
    try:
        named_before = source_file_stat(path, root)
        with open_source_file(path, root) as stream:
            before = os.fstat(stream.fileno())
            if (failure := _size_failure(before.st_size, budget)) is not None:
                return None, failure, consumed
            data = stream.read(min(MAX_FILE_BYTES, budget) + 1)
            consumed = len(data)
            after = os.fstat(stream.fileno())
        named = source_file_stat(path, root)
        failure = _size_failure(len(data), budget)
        if (
            failure is None
            and not (
                _stable_stat(before) == _stable_stat(after)
                and _stable_stat(named_before) == _stable_stat(named)
                # Windows descriptor and path stat expose different ctime semantics.
                and _stable_stat(after)[:-1] == _stable_stat(named)[:-1]
            )
        ):
            failure = ("unverifiable", "file_unreadable")
        return (data, None, consumed) if failure is None else (None, failure, consumed)
    except FileNotFoundError:
        # A missing project/mount is not proof that an individual file was deleted.
        try:
            canonical = path.resolve() == path
        except OSError:
            return None, ("unverifiable", "file_unreadable"), consumed
        failure = (
            ("stale", "file_missing")
            if root.is_dir() and canonical
            else ("unverifiable", "root_unavailable")
        )
        return None, failure, consumed
    except OSError:
        return None, ("unverifiable", "file_unreadable"), consumed


@dataclass(slots=True)
class _PageBudget:
    root: Path
    started: float = field(default_factory=time.monotonic)
    remaining: int = MAX_PAGE_BYTES
    files: dict[str, tuple[bytes | None, _FileFailure | None]] = field(
        default_factory=dict
    )
    lines: dict[str, list[str]] = field(default_factory=dict)


def _read_cached_file(
    budget: _PageBudget,
    relative: str,
) -> tuple[bytes | None, _FileFailure | None]:
    if relative in budget.files:
        return budget.files[relative]
    if time.monotonic() - budget.started >= MAX_CHECK_SECONDS or budget.remaining <= 0:
        return None, ("unverifiable", "verification_budget_exceeded")
    data, failure, consumed = _read_file(
        budget.root / relative, budget.root, budget.remaining
    )
    budget.remaining = max(0, budget.remaining - consumed)
    budget.files[relative] = (data, failure)
    return data, failure


def _file_lines(budget: _PageBudget, relative: str, data: bytes) -> list[str] | None:
    cached = budget.lines.get(relative)
    if cached is not None:
        return cached
    try:
        decoded = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    normalized = decoded.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized:
        lines: list[str] = []
    else:
        body = normalized[:-1] if normalized.endswith("\n") else normalized
        lines = body.split("\n")
    budget.lines[relative] = lines
    return lines


def _verify_line_slice(
    budget: _PageBudget,
    relative: str,
    line_start: int,
    line_end: int,
    expected_text: str,
) -> _FileFailure:
    data, failure = _read_cached_file(budget, relative)
    if data is None:
        return failure or ("unverifiable", "file_unreadable")
    lines = _file_lines(budget, relative, data)
    if lines is None:
        return "unverifiable", "file_unreadable"
    if line_start < 1 or line_end < line_start or line_end > len(lines):
        return "stale", "range_out_of_bounds"
    actual = "\n".join(lines[line_start - 1 : line_end])
    if actual == expected_text:
        return "current", None
    return "stale", "content_changed"


def _check_paths(
    budget: _PageBudget,
    source: IndexSource,
    expected: dict[str, str],
) -> dict[str, _FileFailure]:
    checks: dict[str, _FileFailure] = {}
    for relative, identity in expected.items():
        data, failure = _read_cached_file(budget, relative)
        if data is not None:
            current = _identity(budget.root / relative, budget.root, source, data)
            reason = None if _matches(source, identity, current) else "content_changed"
            checks[relative] = ("current" if reason is None else "stale", reason)
        elif failure is not None:
            checks[relative] = failure
    return checks


def _source_checks(
    budget: _PageBudget,
    source: IndexSource,
    snapshot: PublicationSnapshot,
    paths: tuple[str, ...],
) -> dict[str, _FileFailure]:
    try:
        for path in paths:
            validate_rel_path(path)
        proof_paths = {path: path for path in paths}
        if source == "vault":
            from .config._settings import get_config

            docs_dir = budget.root / get_config().docs_dir
            proof_paths = {
                path: vault_document_id(relative)
                for path in paths
                if (relative := vault_relative_path(budget.root / path, docs_dir))
                is not None
            }
        ledger_started = time.monotonic()
        expected = snapshot.ledger.publication_content_for_paths(
            snapshot.proof.compatibility_key, tuple(proof_paths.values())
        )
        # SQLite ledger lookup latency must not consume the disk-read budget.
        budget.started += time.monotonic() - ledger_started
        expected = {
            path: expected[identity]
            for path, identity in proof_paths.items()
            if identity in expected
        }
        checks = _check_paths(budget, source, expected)
        snapshot.validate()
        return checks
    except Exception:
        return {}


def _stamp_result(
    result: SearchResult | DocumentSearchResult,
    outcome: _FileFailure,
    drift: dict[tuple[IndexSource, str], DriftedFile],
) -> None:
    freshness, reason = outcome
    result.freshness = freshness
    if freshness == "stale":
        source = hit_source(result)
        path = hit_file_path(result)
        drift[(source, path)] = DriftedFile(source, path, reason or "content_changed")
    result.stale_reason = reason


def verify_search_hits(
    root: Path,
    results: Sequence[SearchResult | DocumentSearchResult],
    snapshots: dict[IndexSource, PublicationSnapshot] | None = None,
) -> tuple[DriftedFile, ...]:
    """Check only the delivered page, once per file, with no cross-request cache.

    Results carrying a path and line range are verified directly against the
    file's current lines on disk. Results without a line range fall back to
    committed publication evidence when available.
    """
    budget = _PageBudget(root.resolve())
    drift: dict[tuple[IndexSource, str], DriftedFile] = {}
    fallback_indices: list[int] = []

    for index, result in enumerate(results):
        path = hit_file_path(result)
        if not path:
            _stamp_result(result, ("unverifiable", "missing_path"), drift)
            continue
        try:
            validate_rel_path(path)
        except ValueError:
            _stamp_result(result, ("unverifiable", "invalid_path"), drift)
            continue
        line_range = _line_range(result)
        if line_range is None:
            fallback_indices.append(index)
            continue
        expected_text = _indexed_text(result)
        if not expected_text:
            _stamp_result(result, ("unverifiable", "missing_content"), drift)
            continue
        outcome = _verify_line_slice(
            budget, path, line_range[0], line_range[1], expected_text
        )
        _stamp_result(result, outcome, drift)

    if fallback_indices:
        fallback_checks: dict[tuple[IndexSource, str], _FileFailure] = {}
        if snapshots:
            for source, snapshot in snapshots.items():
                paths = tuple(
                    dict.fromkeys(
                        hit_file_path(results[i])
                        for i in fallback_indices
                        if hit_source(results[i]) == source
                    )
                )
                if not paths:
                    continue
                fallback_checks.update(
                    {
                        (source, path): observation
                        for path, observation in _source_checks(
                            budget, source, snapshot, paths
                        ).items()
                    }
                )
        for index in fallback_indices:
            result = results[index]
            key = (hit_source(result), hit_file_path(result))
            outcome = fallback_checks.get(key, ("unverifiable", "missing_line_range"))
            _stamp_result(result, outcome, drift)

    return tuple(drift.values())
