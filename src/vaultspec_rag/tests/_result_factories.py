"""Build search result models for tests that rank, filter or render them.

Each factory builds the production model directly; a test that needs a
structure these do not set passes it to the model itself.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..search._models import (
    DocumentSearchResult,
    PreprocessedSource,
    ResultLocation,
    ResultText,
    SearchResult,
    VaultRecord,
)

if TYPE_CHECKING:
    from ..search._models import FileOnDiskCheck


def record_of(result: SearchResult) -> VaultRecord:
    """The vault record of a hit a test knows came from the vault."""
    assert result.vault_record is not None, f"{result.id} carries no vault record"
    return result.vault_record


def preprocessed_of(result: SearchResult) -> PreprocessedSource:
    """The preprocessed source of a hit a test knows a hook produced."""
    assert result.preprocessed_source is not None, f"{result.id} is not preprocessed"
    return result.preprocessed_source


def vault_result(  # noqa: PLR0913 - each keyword is one optional frontmatter fact.
    result_id: str,
    path: str,
    *,
    score: float = 0.5,
    title: str = "",
    preview: str = "",
    indexed_text: str = "",
    doc_type: str | None = None,
    feature: str | None = None,
    date: str | None = None,
    status: str | None = None,
    related: list[str] | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
    section: str | None = None,
    file_on_disk: FileOnDiskCheck = "not_checked",
) -> SearchResult:
    """A vault hit with its frontmatter facts."""
    return SearchResult(
        id=result_id,
        source="vault",
        title=title,
        score=score,
        location=ResultLocation(
            path=path, line_start=line_start, line_end=line_end, section=section
        ),
        text=ResultText(preview_excerpt=preview, indexed_chunk_text=indexed_text),
        vault_record=VaultRecord(
            doc_type=doc_type,
            feature=feature,
            date=date,
            status=status,
            related=related or [],
        ),
        rerank_text=indexed_text or None,
        file_on_disk=file_on_disk,
    )


def code_result(  # noqa: PLR0913 - each keyword is one optional location fact.
    path: str,
    *,
    result_id: str | None = None,
    score: float = 0.5,
    preview: str = "",
    indexed_text: str = "",
    language: str | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
    file_on_disk: FileOnDiskCheck = "not_checked",
) -> SearchResult:
    """A codebase hit outside any parsed definition."""
    return SearchResult(
        id=path if result_id is None else result_id,
        source="codebase",
        title=path,
        score=score,
        location=ResultLocation(
            path=path, line_start=line_start, line_end=line_end, language=language
        ),
        text=ResultText(preview_excerpt=preview, indexed_chunk_text=indexed_text),
        rerank_text=indexed_text or None,
        file_on_disk=file_on_disk,
    )


def document_result(
    result_id: str,
    path: str,
    *,
    score: float = 0.5,
    title: str = "",
    indexed_text: str = "",
) -> DocumentSearchResult:
    """An extracted-document hit."""
    return DocumentSearchResult(
        id=result_id,
        title=title,
        score=score,
        location=ResultLocation(path=path),
        text=ResultText(preview_excerpt=indexed_text, indexed_chunk_text=indexed_text),
        rerank_text=indexed_text or None,
    )
