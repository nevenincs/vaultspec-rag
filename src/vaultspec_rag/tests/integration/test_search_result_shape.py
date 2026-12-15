"""Result-shape tests: grouped labels in human and JSON output.

Pure (no GPU): the codebase mapping, the rendering helpers and the JSON
serialization of ``SearchResult`` are exercised, confirming that each label sits in
its named structure, that labels never sit beside the indexed text as flat
keys, and that the human form names a code chunk's definition and part.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest

from ..._search_state import (
    AbsenceAuthority,
    IndexFreshness,
    SearchAvailability,
    SearchSourceFact,
    search_readiness_block,
)
from ...cli._render import (
    _display_search_results,
    _search_result_meta_line,
    _search_result_symbol_line,
)
from ...search._result_shaping import map_codebase_results
from .._result_factories import code_result, vault_result

if TYPE_CHECKING:
    from ...search._models import SearchResult

pytestmark = [pytest.mark.unit]


def _continuation_part() -> SearchResult:
    """Part 2 of 3 of a closure inside a method, mapped from its stored row."""
    stored_hit: dict[str, object] = {
        "id": "chunk",
        "path": "src/pkg/packer.py",
        "language": "python",
        "content": '        total += row\n        label = "class_name: X"',
        "line_start": 41,
        "line_end": 80,
        "node_type": "function_definition",
        "function_name": "partition.cut_penalty",
        "class_name": "Packer",
        "module_path": "pkg.packer",
        "signature": "        def cut_penalty(row):",
        "part": 2,
        "part_count": 3,
        "previous_part": "12-40",
        "next_part": "81-99",
        "_relevance_score": 0.6,
    }
    (result,) = map_codebase_results([stored_hit])
    return result


def _keys(value: object) -> set[str]:
    """Every mapping key in a serialized block, at any depth."""
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in cast("dict[str, object]", value).items():
            found |= {key} | _keys(item)
    elif isinstance(value, list):
        for item in cast("list[object]", value):
            found |= _keys(item)
    return found


class TestResultShape:
    """Labels render (human) and serialize (JSON) in their structures."""

    def test_meta_line_surfaces_status_and_related(self) -> None:
        line = _search_result_meta_line(
            {
                "vault_record": {
                    "doc_type": "adr",
                    "feature": "service-concurrency",
                    "status": "accepted",
                    "date": "2026-06-12",
                    "related": ["a", "b"],
                }
            }
        )
        assert line is not None
        assert "adr" in line
        assert "status: accepted" in line
        assert "related: a, b" in line

    def test_meta_line_omits_absent_status(self) -> None:
        line = _search_result_meta_line(
            {"vault_record": {"doc_type": "exec", "feature": "x", "related": []}}
        )
        assert line is not None
        assert "status:" not in line

    def test_codebase_result_has_no_meta_line(self) -> None:
        assert (
            _search_result_meta_line({"location": {"path": "a.py", "language": "py"}})
            is None
        )

    def test_symbol_line_names_kind_qualified_name_and_part(self) -> None:
        line = _search_result_symbol_line(_continuation_part().model_dump(mode="json"))
        assert line == (
            "in nested function pkg.packer.Packer.partition.cut_penalty"
            " | part 2 of 3 (previous 12-40, next 81-99)"
        )

    def test_vault_result_json_carries_its_record(self) -> None:
        payload = vault_result(
            "adr/x",
            ".vault/adr/x.md",
            title="t",
            preview="s",
            doc_type="adr",
            feature="svc",
            date="2026-06-12",
            status="accepted",
            related=["a", "b"],
        ).model_dump(mode="json")
        assert payload["vault_record"] == {
            "doc_type": "adr",
            "feature": "svc",
            "date": "2026-06-12",
            "status": "accepted",
            "related": ["a", "b"],
        }

    def test_human_render_includes_meta(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        results: list[dict[str, object]] = [
            vault_result(
                "adr/x",
                ".vault/adr/x.md",
                preview="body text",
                doc_type="adr",
                feature="svc",
                status="accepted",
                date="2026-06-12",
                related=["a"],
            ).model_dump(mode="json")
        ]
        _display_search_results(results, "vault")
        out = capsys.readouterr().out
        assert "status: accepted" in out
        assert "feature: svc" in out
        assert "body text" in out

    def test_human_render_names_the_definition_above_the_text(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _display_search_results([_continuation_part().model_dump(mode="json")], "code")
        lines = capsys.readouterr().out.splitlines()
        assert lines[0].startswith("1. src/pkg/packer.py:41-80")
        assert "in nested function pkg.packer.Packer.partition.cut_penalty" in lines[1]
        assert "part 2 of 3" in lines[1]
        assert lines[2].strip() == "continues: def cut_penalty(row):"
        assert lines[3].strip() == "total += row"

    def test_continuation_part_json_groups_every_label(self) -> None:
        """Each label sits in its structure; the text holds only file content.

        Re-adding any flat label field (``class_name``, ``part``, ...) to the
        result model fails the exact key-set assertion below, and so does a
        codebase mapping that stops passing ``enclosing_symbol`` or
        ``split_definition``.
        """
        payload = _continuation_part().model_dump(mode="json")
        assert set(payload) == {
            "id",
            "source",
            "title",
            "score",
            "location",
            "text",
            "enclosing_symbol",
            "split_definition",
            "file_on_disk",
        }
        assert payload["split_definition"] == {
            "part": 2,
            "part_count": 3,
            "definition_signature": "        def cut_penalty(row):",
            "previous_part_lines": {"line_start": 12, "line_end": 40},
            "next_part_lines": {"line_start": 81, "line_end": 99},
        }
        readiness = search_readiness_block(
            (
                SearchSourceFact(
                    source="code",
                    availability=SearchAvailability.USABLE,
                    index_freshness=IndexFreshness.CURRENT,
                    absence_authority=AbsenceAuthority.AUTHORITATIVE,
                ),
            )
        )
        # One word must not name both the per-hit disk check and the
        # published generation: each key names its own subject.
        assert "freshness" not in _keys(payload)
        assert "freshness" not in _keys(readiness)
        assert "index_freshness" in _keys(readiness)

    def test_service_serialization_preserves_rank_order_and_exact_shape(self) -> None:
        """Readiness wrapping must not reorder hits or erase result metadata.

        Mutation proof: removing ``status`` and ``related`` from the transport model
        failed on the exact ``payload[0]["status"]`` assertion (exit 1); restoring
        both fields passed this test (exit 0).

        Excluding ``file_on_disk`` from serialization failed its payload assertion
        (exit 1); restoring the field passed this test (exit 0).
        """
        first = vault_result(
            "first",
            ".vault/adr/first.md",
            title="First",
            score=0.91,
            preview="first body",
            indexed_text="first body and the rest of its chunk",
            doc_type="adr",
            feature="readiness",
            date="2026-09-08",
            status="accepted",
            related=["decision", "plan"],
        )
        first.rerank_text = "private full content"
        second = code_result(
            "src/second.py",
            result_id="second",
            score=0.73,
            preview="def second(): ...",
            language="python",
            line_start=4,
            line_end=7,
        )
        second.file_on_disk = "changed_since_index"
        second.file_on_disk_reason = "content_changed"

        payload = [result.model_dump(mode="json") for result in (first, second)]

        assert [item["id"] for item in payload] == ["first", "second"]
        assert [item["score"] for item in payload] == [0.91, 0.73]
        assert payload[0] == {
            "id": "first",
            "source": "vault",
            "title": "First",
            "score": 0.91,
            "location": {"path": ".vault/adr/first.md"},
            "text": {
                "preview_excerpt": "first body",
                "indexed_chunk_text": "first body and the rest of its chunk",
            },
            "vault_record": {
                "doc_type": "adr",
                "feature": "readiness",
                "date": "2026-09-08",
                "status": "accepted",
                "related": ["decision", "plan"],
            },
            "file_on_disk": "not_checked",
        }
        assert payload[1] == {
            "id": "second",
            "source": "codebase",
            "title": "src/second.py",
            "score": 0.73,
            "location": {
                "path": "src/second.py",
                "line_start": 4,
                "line_end": 7,
                "language": "python",
            },
            "text": {"preview_excerpt": "def second(): ...", "indexed_chunk_text": ""},
            "file_on_disk": "changed_since_index",
            "file_on_disk_reason": "content_changed",
        }
