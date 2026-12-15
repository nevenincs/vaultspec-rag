"""Real-payload tests for document-native result shaping."""

from __future__ import annotations

import pytest

from ..search._models import ResultPassage, SearchResult
from ..search._result_shaping import (
    MAX_PASSAGES_PER_RESULT,
    PASSAGE_PAIRS_PER_PAGE,
    map_codebase_results,
    map_document_results,
    passage_pairs,
    select_combined_results,
    vault_row_passages,
)
from ._result_factories import code_result, document_result, vault_result

pytestmark = pytest.mark.unit


def test_document_result_retains_identity_locator_metadata_and_rerank_text() -> None:
    content = "Full extracted content used for reranking"
    results = map_document_results(
        [
            {
                "id": "chunk-1",
                "source_path": "manuals/guide.bin",
                "title": "Guide",
                "section": "Setup",
                "anchor": "page-4",
                "content": content,
                "locator_kind": "page",
                "locator_value_int": 4,
                "document_metadata": {"owner": "docs"},
                "unit_metadata": {"language": "en"},
                "extractor_id": "extractor",
                "extractor_version": "2",
                "_relevance_score": 0.75,
            }
        ]
    )
    assert len(results) == 1
    result = results[0]
    assert result.rerank_text == content
    assert result.model_dump(mode="json") == {
        "id": "chunk-1",
        "source": "document",
        "title": "Guide",
        "score": 0.75,
        "location": {
            "path": "manuals/guide.bin",
            "section": "Setup",
            "anchor": "page-4",
            "native_locator": {"kind": "page", "value": 4},
        },
        "text": {"preview_excerpt": content, "indexed_chunk_text": content},
        "extraction": {
            "extractor_id": "extractor",
            "extractor_version": "2",
            "document_metadata": {"owner": "docs"},
            "unit_metadata": {"language": "en"},
        },
        "file_on_disk": "not_checked",
    }


def test_preprocessed_code_result_names_its_original_file_and_locator() -> None:
    [result] = map_codebase_results(
        [
            {
                "id": "p1",
                "path": "reports/q3.pdf.txt",
                "content": "Revenue rose.",
                "source_path": "reports/q3.pdf",
                "preprocessor_id": "pdf-text",
                "anchor": "reports/q3.pdf#page=3",
                "locator_kind": "page",
                "locator_value_int": 3,
                "locator_end_int": 4,
            }
        ]
    )
    wire = result.model_dump(mode="json")
    assert wire["preprocessed_source"] == {
        "original_path": "reports/q3.pdf",
        "preprocessor_id": "pdf-text",
    }
    assert wire["location"] == {
        "path": "reports/q3.pdf.txt",
        "anchor": "reports/q3.pdf#page=3",
        "native_locator": {"kind": "page", "value": 3, "end": 4},
    }
    assert "enclosing_symbol" not in wire


def test_code_and_document_results_carry_the_whole_chunk_beside_a_preview() -> None:
    content = "def handler():\n" + "    step()\n" * 100 + "    return TAIL\n"
    [code] = map_codebase_results([{"id": "c", "path": "a.py", "content": content}])
    [document] = map_document_results(
        [{"id": "d", "source_path": "a.bin", "content": content}]
    )
    for result in (code, document):
        assert result.text.indexed_chunk_text == content
        assert result.text.preview_excerpt == content[:200].strip()


def test_invalid_document_metadata_does_not_escape_as_mis_shaped_hit() -> None:
    assert (
        map_document_results(
            [
                {
                    "id": "chunk-1",
                    "source_path": "manuals/guide.bin",
                    "content": "content",
                    "document_metadata": "invalid",
                    "unit_metadata": {},
                }
            ]
        )
        == []
    )


def test_combined_selection_is_stable_across_equal_domain_scores() -> None:
    vault = vault_result("v", "z.md", title="Vault", score=0.5)
    code = code_result("a.py", result_id="c", score=0.5)
    document = document_result("d", "a.bin", title="Document", score=0.8)
    assert select_combined_results([code, vault, document], 2) == [document, vault]


def test_vault_row_passages_read_text_at_their_stored_offsets() -> None:
    content = "## Options\n\nFirst option text.\n\nSecond option text."
    first = content.index("First")
    second = content.index("Second")
    passages = vault_row_passages(
        {
            "passages": [
                {
                    "start": first,
                    "end": first + len("First option text."),
                    "line_start": 12,
                    "line_end": 12,
                    "section": "Options",
                },
                {
                    "start": second,
                    "end": len(content),
                    "line_start": 14,
                    "line_end": 14,
                    "section": "Options",
                },
            ]
        },
        content,
    )
    assert [passage.text for passage in passages] == [
        "First option text.",
        "Second option text.",
    ]
    assert [passage.line_start for passage in passages] == [12, 14]


def test_vault_row_passages_skip_entries_that_do_not_fit_the_content() -> None:
    content = "short"
    passages = vault_row_passages(
        {
            "passages": [
                {"start": 0, "end": 99, "line_start": 1, "line_end": 1, "section": ""},
                {"start": 0, "end": 5, "line_start": 1, "section": ""},
                "not an entry",
                {"start": 0, "end": 5, "line_start": 3, "line_end": 3, "section": ""},
            ]
        },
        content,
    )
    assert [(p.text, p.line_start) for p in passages] == [("short", 3)]


def test_a_vault_row_without_passages_yields_none() -> None:
    assert vault_row_passages({"content": "legacy"}, "legacy") == ()


def _located(result_id: str, candidates: int) -> SearchResult:
    result = vault_result(
        result_id, f".vault/adr/{result_id}.md", title=result_id, preview="chunk head"
    )
    result.passages = tuple(
        ResultPassage(f"{result_id} passage {n}", 10 + n, 10 + n, "Options")
        for n in range(candidates)
    )
    return result


def test_passage_pairs_spend_the_page_budget_in_rank_order() -> None:
    page = [_located(f"r{rank}", MAX_PASSAGES_PER_RESULT) for rank in range(6)]
    pairs, owners = passage_pairs("query", page)
    scored = {owner.id for owner, _ in owners}
    whole_results = PASSAGE_PAIRS_PER_PAGE // MAX_PASSAGES_PER_RESULT
    # Dropping the budget scores every result on the page, and this fails.
    assert scored == {f"r{rank}" for rank in range(whole_results)}
    assert len(pairs) == whole_results * MAX_PASSAGES_PER_RESULT
    assert all(query == "query" for query, _ in pairs)
    assert all(result.text.preview_excerpt == "chunk head" for result in page)


def test_passage_pairs_never_split_a_result_across_the_budget() -> None:
    full, leftover = divmod(PASSAGE_PAIRS_PER_PAGE - 2, MAX_PASSAGES_PER_RESULT)
    page = [_located(f"r{rank}", MAX_PASSAGES_PER_RESULT) for rank in range(full)]
    page.append(_located("tail", leftover))
    # Two pairs of budget remain: the next result needs three, and the one
    # after it, which would fit, is still not scored out of rank order.
    page += [_located("overruns", 3), _located("later", 2)]
    _pairs, owners = passage_pairs("query", page)
    assert {owner.id for owner, _ in owners} == {
        *(f"r{rank}" for rank in range(full)),
        "tail",
    }


def test_a_single_candidate_is_not_scored() -> None:
    page = [_located("single", 1)]
    pairs, _owners = passage_pairs("query", page)
    assert pairs == []
    assert page[0].text.preview_excerpt == "chunk head"
