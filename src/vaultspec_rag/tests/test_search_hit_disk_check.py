"""The delivered-hit disk check verifies real files on disk within per-page bounds."""

from __future__ import annotations

import hashlib
import os
import sys
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

import pytest

from .. import _search_disk_check, store_schema
from .._publication_state import PublicationSnapshot
from .._search_disk_check import (
    MAX_FILE_BYTES,
    MAX_PAGE_BYTES,
    verify_search_hits,
)
from .._source_types import IndexSource, PublicSourceType
from ..config._settings import get_config
from ..indexer._publication_proof import ProofEvidence
from ..indexer._run_ledger_models import FETCH_BATCH, RunAuthority
from ..indexer._run_ledger_runtime import RunLedger
from ..indexer._vault_fingerprint import fingerprint_bytes
from ..indexer._vault_identity import vault_document_id, vault_relative_path
from ..search._models import (
    DocumentSearchResult,
    PreprocessedSource,
    ResultLocation,
    ResultPassage,
    ResultText,
    SearchResult,
)
from ._run_ledger_test_support import (
    ledger_test_publish_and_compact,
    ledger_test_signature,
)

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path
    from types import FrameType

pytestmark = pytest.mark.unit


def _published(
    root: Path, relative: str, data: bytes, source: IndexSource = "code"
) -> PublicationSnapshot:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    digest = (
        fingerprint_bytes(path, root, data)
        if source == "vault"
        else hashlib.blake2b(data).hexdigest()
    )
    proof_path = relative
    if source == "vault":
        docs_relative = vault_relative_path(path, root / get_config().docs_dir)
        assert docs_relative is not None
        proof_path = vault_document_id(docs_relative)
    ledger = RunLedger(root / "runs.sqlite3")
    signature = replace(
        ledger_test_signature(root),
        source_type=PublicSourceType(source),
        collection_identity={
            "code": store_schema.CODE_COLLECTION,
            "vault": store_schema.VAULT_COLLECTION,
            "document": store_schema.DOCUMENT_COLLECTION,
        }[source],
    )
    generation = ledger.start_generation(signature)
    ledger.establish_verified_publication(
        generation.generation_id,
        RunAuthority.REBUILD,
        (ProofEvidence(proof_path, digest, ("point-0",)),),
    )
    ledger_test_publish_and_compact(ledger, generation.generation_id)
    proof, token = ledger.acquire_current_publication_snapshot(
        source_type=signature.source_type,
        root_identity=signature.root_identity,
        backend_identity=signature.backend_identity,
    )
    return PublicationSnapshot(proof, ledger, token)


def _hit(
    path: str = "src/a.py",
    *,
    lines: tuple[int, int] | None = (1, 1),
    content: str = "return 'old'",
    snippet: str | None = None,
    source: Literal["vault", "codebase"] = "codebase",
) -> SearchResult:
    line_start, line_end = lines if lines is not None else (None, None)
    return SearchResult(
        id="point-0",
        title="a",
        score=0.9,
        location=ResultLocation(path=path, line_start=line_start, line_end=line_end),
        text=ResultText(
            preview_excerpt=content if snippet is None else snippet,
            indexed_chunk_text=content,
        ),
        source=source,
        rerank_text=content,
    )


def _doc_hit(
    path: str = "report.pdf", content: str = "extracted text"
) -> DocumentSearchResult:
    return DocumentSearchResult(
        id="point-0",
        title="Report",
        score=0.8,
        location=ResultLocation(path=path),
        text=ResultText(preview_excerpt=content, indexed_chunk_text=content),
    )


def test_changed_file_marks_every_delivered_chunk_and_preserves_ranking(
    tmp_path: Path,
) -> None:
    path = tmp_path / "src/a.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"return 'old'\n")
    observed = path.stat()
    # The same size and mtime must not be mistaken for matching content.
    path.write_bytes(b"return 'new'\n")
    os.utime(path, ns=(observed.st_atime_ns, observed.st_mtime_ns))

    hits = [_hit(), _hit().model_copy(update={"id": "point-1", "score": 0.3})]
    drift = verify_search_hits(tmp_path, hits)
    assert [(item.source, item.path, item.reason) for item in drift] == [
        ("code", "src/a.py", "content_changed")
    ]
    assert [hit.file_on_disk for hit in hits] == [
        "changed_since_index",
        "changed_since_index",
    ]
    assert [hit.file_on_disk_reason for hit in hits] == [
        "content_changed",
        "content_changed",
    ]
    assert [hit.score for hit in hits] == [0.9, 0.3]
    assert [hit.text.preview_excerpt for hit in hits] == [
        "return 'old'",
        "return 'old'",
    ]


def test_unchanged_file_is_current_and_deleted_file_is_stale(tmp_path: Path) -> None:
    path = tmp_path / "src/a.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"return 'old'\n")
    hit = _hit()
    assert verify_search_hits(tmp_path, [hit]) == ()
    assert hit.file_on_disk == "matches_index"
    assert hit.file_on_disk_reason is None

    path.unlink()
    drift = verify_search_hits(tmp_path, [hit])
    assert [(item.source, item.path, item.reason) for item in drift] == [
        ("code", "src/a.py", "file_missing")
    ]
    assert hit.file_on_disk == "changed_since_index"
    assert hit.file_on_disk_reason == "file_missing"


def test_file_edit_outside_the_hit_lines_remains_current(tmp_path: Path) -> None:
    path = tmp_path / "src/a.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"return 'old'\n# revised\n")
    hit = _hit()
    assert verify_search_hits(tmp_path, [hit]) == ()
    assert hit.file_on_disk == "matches_index"
    assert hit.file_on_disk_reason is None


def test_range_out_of_bounds_marks_hit_stale(tmp_path: Path) -> None:
    path = tmp_path / "src/a.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"return 'old'\n")
    too_far = _hit(lines=(1, 5))
    zero_start = _hit(lines=(0, 1))
    inverted = _hit(lines=(2, 1))
    drift = verify_search_hits(tmp_path, [too_far, zero_start, inverted])
    assert [(item.source, item.path, item.reason) for item in drift] == [
        ("code", "src/a.py", "range_out_of_bounds")
    ]
    assert [h.file_on_disk for h in (too_far, zero_start, inverted)] == [
        "changed_since_index",
        "changed_since_index",
        "changed_since_index",
    ]
    assert [h.file_on_disk_reason for h in (too_far, zero_start, inverted)] == [
        "range_out_of_bounds",
        "range_out_of_bounds",
        "range_out_of_bounds",
    ]


def test_unreadable_oversized_and_missing_range_are_not_checked(
    tmp_path: Path,
) -> None:
    # A directory at the target path triggers a real non-regular-file OSError.
    unreadable_dir = tmp_path / "src/dir_instead_of_file.py"
    unreadable_dir.mkdir(parents=True, exist_ok=True)
    unreadable_hit = _hit("src/dir_instead_of_file.py")

    oversized = tmp_path / "src/big.py"
    oversized.write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    oversized_hit = _hit("src/big.py", content="x")

    no_range_hit = _hit(lines=None)

    assert (
        verify_search_hits(tmp_path, [unreadable_hit, oversized_hit, no_range_hit])
        == ()
    )
    assert unreadable_hit.file_on_disk == "not_checked"
    assert unreadable_hit.file_on_disk_reason == "file_unreadable"
    assert oversized_hit.file_on_disk == "not_checked"
    assert oversized_hit.file_on_disk_reason == "file_too_large"
    assert no_range_hit.file_on_disk == "not_checked"
    assert no_range_hit.file_on_disk_reason == "missing_line_range"


def test_page_byte_budget_bounds_large_pages_and_reports_reason(
    tmp_path: Path,
) -> None:
    chunk_size = MAX_FILE_BYTES - 1024
    hits: list[SearchResult] = []
    file_count = (MAX_PAGE_BYTES // chunk_size) + 2
    for index in range(file_count):
        rel = f"src/f{index}.py"
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        line = "a" * chunk_size
        path.write_text(f"{line}\n", encoding="utf-8")
        hits.append(_hit(rel, content=line))

    assert verify_search_hits(tmp_path, hits) == ()
    assert hits[0].file_on_disk == "matches_index"
    assert hits[-1].file_on_disk == "not_checked"
    assert hits[-1].file_on_disk_reason == "verification_budget_exceeded"


def test_vault_passage_slice_ignores_frontmatter_and_detects_body_drift(
    tmp_path: Path,
) -> None:
    relative = ".vault/adr/example.md"
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (
        b"---\ntags: ['#adr', '#example']\nmodified: '2026-01-02'\n"
        b"---\n# Example\n\nOriginal.\n"
    )
    path.write_bytes(data)
    passage = ResultPassage("Original.", 7, 7, "")
    hit = _hit(
        relative,
        lines=(7, 7),
        content="# Example\n\nOriginal.",
        snippet="Original.",
        source="vault",
    ).model_copy(update={"passages": (passage,)})
    verify_search_hits(tmp_path, [hit])
    assert hit.file_on_disk == "matches_index"
    assert hit.file_on_disk_reason is None

    path.write_bytes(data.replace(b"Original.", b"Revised."))
    verify_search_hits(tmp_path, [hit])
    assert hit.file_on_disk == "changed_since_index"
    assert hit.file_on_disk_reason == "content_changed"


def test_document_freshness_keeps_publication_proof_or_reports_missing_range(
    tmp_path: Path,
) -> None:
    snapshot = _published(tmp_path, "report.pdf", b"%PDF original", "document")
    hit = _doc_hit()
    assert verify_search_hits(tmp_path, [hit], {}) == ()
    assert hit.file_on_disk == "not_checked"
    assert hit.file_on_disk_reason == "missing_line_range"

    (tmp_path / "report.pdf").write_bytes(b"%PDF changed")
    verify_search_hits(tmp_path, [hit], {"document": snapshot})
    assert hit.file_on_disk == "changed_since_index"
    assert hit.file_on_disk_reason == "content_changed"


def test_content_lookup_is_path_bounded_and_does_not_hydrate_point_lists(
    tmp_path: Path,
) -> None:
    snapshot = _published(tmp_path, "src/a.py", b"return 'old'\n")
    key = snapshot.proof.compatibility_key
    assert snapshot.ledger.publication_content_for_paths(
        key, ("src/a.py", "absent")
    ) == {"src/a.py": hashlib.blake2b(b"return 'old'\n").hexdigest()}
    with pytest.raises(ValueError, match="at most"):
        snapshot.ledger.publication_content_for_paths(
            key, ("src/a.py",) * (FETCH_BATCH + 1)
        )


@contextmanager
def _file_reads() -> Generator[list[FrameType]]:
    """Observe real reads; the result exposes no I/O-count diagnostic."""
    previous = sys.getprofile()
    reads: list[FrameType] = []

    def observe(
        frame: FrameType,
        event: Literal["call", "return", "c_call", "c_return", "c_exception"],
        arg: object,
    ) -> None:
        if previous is not None:
            previous(frame, event, arg)
        if event == "call" and frame.f_code is _search_disk_check._read_file.__code__:
            reads.append(frame)

    sys.setprofile(observe)
    try:
        yield reads
    finally:
        sys.setprofile(previous)


def test_delivered_chunks_share_one_file_read(
    tmp_path: Path,
) -> None:
    path = tmp_path / "src/a.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"return 'old'\n")
    hits = [_hit(), _hit().model_copy(update={"id": "point-1"})]
    with _file_reads() as reads:
        verify_search_hits(tmp_path, hits)
    assert [hit.file_on_disk for hit in hits] == ["matches_index", "matches_index"]
    assert len(reads) == 1


def test_combined_domains_share_the_same_physical_file_read(
    tmp_path: Path,
) -> None:
    data = b"return 'old'\n"
    document = _published(tmp_path, "shared.md", data, "document")
    (tmp_path / "shared.md").write_bytes(b"return 'new'\n")
    hits: list[SearchResult | DocumentSearchResult] = [
        _hit("shared.md"),
        _doc_hit("shared.md", "old"),
    ]
    with _file_reads() as reads:
        verify_search_hits(tmp_path, hits, {"document": document})
    assert [hit.file_on_disk for hit in hits] == [
        "changed_since_index",
        "changed_since_index",
    ]
    assert len(reads) == 1


def test_vault_and_code_share_physical_reads(
    tmp_path: Path,
) -> None:
    relative = ".vault/adr/shared.document.md"
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"# Shared document\n\nOriginal.\n")
    hits = [
        _hit(relative, lines=(1, 3), content="# Shared document\n\nOriginal."),
        _hit(
            relative,
            lines=(3, 3),
            content="# Shared document\n\nOriginal.",
            snippet="Original.",
            source="vault",
        ).model_copy(
            update={
                "id": "vault-point",
                "passages": (ResultPassage("Original.", 3, 3, ""),),
            }
        ),
    ]
    with _file_reads() as reads:
        verify_search_hits(tmp_path, hits)
    assert [hit.file_on_disk for hit in hits] == ["matches_index", "matches_index"]
    assert len(reads) == 1


def test_missing_root_and_unsafe_paths_are_not_confirmed_drift(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    path = root / "src/a.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"return 'old'\n")

    unsafe = _hit("../outside.py")
    assert verify_search_hits(root, [unsafe]) == ()
    assert unsafe.file_on_disk == "not_checked"
    assert unsafe.file_on_disk_reason == "invalid_path"

    root.rename(tmp_path / "offline")
    hit = _hit()
    assert verify_search_hits(root, [hit]) == ()
    assert hit.file_on_disk == "not_checked"
    assert hit.file_on_disk_reason == "root_unavailable"


def test_crlf_and_form_feed_lines_match_indexed_slices(tmp_path: Path) -> None:
    path = tmp_path / "src/a.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"first = 'a\fb'\r\nsecond = 2\r\n")
    hit = _hit(lines=(1, 2), content="first = 'a\fb'\nsecond = 2")
    assert verify_search_hits(tmp_path, [hit]) == ()
    assert hit.file_on_disk == "matches_index"
    assert hit.file_on_disk_reason is None


def test_non_utf8_file_is_unverifiable(tmp_path: Path) -> None:
    path = tmp_path / "src/bin.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfe\x00\x01\n")
    hit = _hit("src/bin.py", content="text")
    assert verify_search_hits(tmp_path, [hit]) == ()
    assert hit.file_on_disk == "not_checked"
    assert hit.file_on_disk_reason == "file_unreadable"


def test_document_hit_with_line_range_verifies_directly(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_bytes(b"line one\nline two\nline three\n")
    hit = DocumentSearchResult(
        id="point-0",
        title="Notes",
        score=0.8,
        location=ResultLocation(path="notes.txt", line_start=2, line_end=2),
        text=ResultText(preview_excerpt="line two", indexed_chunk_text="line two"),
    )
    assert verify_search_hits(tmp_path, [hit]) == ()
    assert hit.file_on_disk == "matches_index"
    assert hit.file_on_disk_reason is None

    path.write_bytes(b"line one\nline two edited\nline three\n")
    drift = verify_search_hits(tmp_path, [hit])
    assert [(item.source, item.path, item.reason) for item in drift] == [
        ("document", "notes.txt", "content_changed")
    ]
    assert hit.file_on_disk == "changed_since_index"
    assert hit.file_on_disk_reason == "content_changed"


def test_preprocessed_code_hit_without_source_line_range_is_unverifiable(
    tmp_path: Path,
) -> None:
    path = tmp_path / "doc.pdf"
    path.write_bytes(b"%PDF-1.4\n")
    hit = _hit("doc.pdf", lines=(0, 0), content="extracted").model_copy(
        update={
            "preprocessed_source": PreprocessedSource(
                original_path="doc.pdf", preprocessor_id="pdf"
            )
        }
    )
    assert verify_search_hits(tmp_path, [hit], {}) == ()
    assert hit.file_on_disk == "not_checked"
    assert hit.file_on_disk_reason == "missing_line_range"
