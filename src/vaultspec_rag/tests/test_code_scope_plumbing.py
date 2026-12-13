"""A code chunk's scope reaches the store, the embedding input and results.

The chunker's attribution is tested on its own; these follow the scope,
signature and part fields from a chunked file through every hop that
carries them.
"""

from __future__ import annotations

from typing import cast

import pytest

from .._store_models import CodeChunk, _code_chunk_payload
from ..indexer._chunk_worker import chunk_with_ast
from ..indexer._slicing import code_embed_text
from ..search._result_shaping import map_codebase_results

pytestmark = [pytest.mark.unit]

SOURCE = "class Engine:\n    def start(self):\n        return 1\n"


def _method_chunk():
    chunks = chunk_with_ast(SOURCE, "src/motors/engine.py", "python", "python")
    return next(chunk for chunk in chunks if chunk.function_name == "start")


def test_chunked_file_carries_module_class_and_function() -> None:
    chunk = _method_chunk()
    assert (chunk.module_path, chunk.class_name, chunk.function_name) == (
        "motors.engine",
        "Engine",
        "start",
    )
    assert chunk.content == "    def start(self):\n        return 1"


def test_payload_stores_the_scope() -> None:
    payload = _code_chunk_payload(_method_chunk())
    assert (
        payload["module_path"],
        payload["class_name"],
        payload["function_name"],
    ) == ("motors.engine", "Engine", "start")


def test_embedding_input_reads_module_class_function_then_body() -> None:
    assert code_embed_text(_method_chunk()) == (
        "src/motors/engine.py :: motors.engine :: Engine :: start\n"
        "    def start(self):\n        return 1"
    )


def _wire(chunk: CodeChunk) -> dict[str, object]:
    """Shape one stored chunk the way a search serves it."""
    payload = dict(_code_chunk_payload(chunk))
    payload["id"] = payload["chunk_id"]
    [result] = map_codebase_results([payload])
    return result.model_dump(mode="json")


#: The flat keys a result once carried beside its text. None may return: a
#: key spelled like code next to code is what an agent misreads as a label.
_FLAT_LABEL_KEYS = frozenset(
    {
        "path",
        "snippet",
        "content",
        "line_start",
        "line_end",
        "language",
        "node_type",
        "function_name",
        "class_name",
        "module_path",
        "signature",
        "part",
        "part_count",
        "previous_part",
        "next_part",
        "source_path",
        "preprocessor_id",
        "anchor",
        "locator",
        "section",
        "doc_type",
        "feature",
        "date",
        "status",
        "related",
    }
)


def _nulls(value: object) -> list[object]:
    """Every ``None`` anywhere in a wire value."""
    if value is None:
        return [None]
    if isinstance(value, dict):
        items: list[object] = list(cast("dict[str, object]", value).values())
    elif isinstance(value, list):
        items = list(cast("list[object]", value))
    else:
        return []
    return [null for item in items for null in _nulls(item)]


def test_method_result_names_its_enclosing_symbol() -> None:
    wire = _wire(_method_chunk())
    assert wire["enclosing_symbol"] == {
        "kind": "method",
        "qualified_name": "motors.engine.Engine.start",
        "module": "motors.engine",
        "class_path": "Engine",
        "function_path": "start",
        "syntax_node_type": "function_definition",
    }
    assert wire["location"] == {
        "path": "src/motors/engine.py",
        "line_start": 2,
        "line_end": 3,
        "language": "python",
    }
    assert wire["text"] == {
        "preview_excerpt": "def start(self):\n        return 1",
        "indexed_chunk_text": "    def start(self):\n        return 1",
    }
    # An unsplit definition carries no split structure at all.
    assert "split_definition" not in wire


def test_class_body_result_is_a_class() -> None:
    source = "class Engine:\n    WHEELS = 4\n\n    def start(self):\n        return 1\n"
    chunks = chunk_with_ast(source, "src/motors/engine.py", "python", "python")
    body = next(chunk for chunk in chunks if chunk.function_name is None)
    symbol = _wire(body)["enclosing_symbol"]
    assert symbol == {
        "kind": "class",
        "qualified_name": "motors.engine.Engine",
        "module": "motors.engine",
        "class_path": "Engine",
        "syntax_node_type": "class_definition",
    }


def test_module_level_result_is_the_module_and_text_never_becomes_labels() -> None:
    """Label-like words inside the indexed text stay inside ``text``.

    The fixture's own text spells the old flat label keys with values, the way
    a test fixture or a story file does; the result must still say it is
    module-level code of ``fixtures.labels`` and nothing more.
    """
    source = (
        'SCOPE = {"class_name": "IndexPipeline", "function_name": "run",'
        ' "part": 2, "part_count": 3}\n'
    )
    [chunk] = chunk_with_ast(source, "src/fixtures/labels.py", "python", "python")
    wire = _wire(chunk)
    assert wire["enclosing_symbol"] == {
        "kind": "module",
        "qualified_name": "fixtures.labels",
        "module": "fixtures.labels",
    }
    # Removing the flat keys is the point: re-adding any one fails here.
    assert not _FLAT_LABEL_KEYS & set(wire)
    assert "split_definition" not in wire
    text = wire["text"]
    assert isinstance(text, dict)
    assert '"class_name": "IndexPipeline"' in text["indexed_chunk_text"]
    assert _nulls(wire) == []


def test_unparsed_file_has_no_enclosing_symbol() -> None:
    [result] = map_codebase_results(
        [{"id": "c1", "path": "notes/todo.txt", "content": "buy milk"}]
    )
    wire = result.model_dump(mode="json")
    assert set(wire) == {
        "id",
        "source",
        "title",
        "score",
        "location",
        "text",
        "file_on_disk",
    }
    assert wire["location"] == {"path": "notes/todo.txt"}


def _group(index: int, indent: str = "    ") -> str:
    return "\n".join(
        f"{indent}step_{index}_{row} = transform(batch, stage={index}, "
        f"row={row}, mode=MODE)"
        for row in range(10)
    )


#: Three blank-separated statement groups of about 600 characters each: too
#: long for one chunk at the indexer's budget, so it splits into parts.
LONG_SOURCE = "def pipeline(batch):\n" + "\n\n".join(_group(i) for i in range(3)) + "\n"


def _pipeline_parts():
    chunks = chunk_with_ast(LONG_SOURCE, "src/flow/pipeline.py", "python", "python")
    parts = [chunk for chunk in chunks if chunk.function_name == "pipeline"]
    assert len(parts) >= 2, "the fixture no longer splits; nothing below is tested"
    return parts


def test_continuation_carries_signature_and_parts_into_the_payload() -> None:
    parts = _pipeline_parts()
    first, second = parts[0], parts[1]
    assert first.signature is None
    assert second.signature == "def pipeline(batch):"
    payload = _code_chunk_payload(second)
    assert (
        payload["signature"],
        payload["part"],
        payload["part_count"],
        payload["previous_part"],
    ) == (
        "def pipeline(batch):",
        2,
        len(parts),
        f"{first.line_start}-{first.line_end}",
    )


def test_continuation_embeds_its_signature_before_the_body() -> None:
    second = _pipeline_parts()[1]
    assert code_embed_text(second) == (
        "src/flow/pipeline.py :: flow.pipeline :: pipeline\n"
        "def pipeline(batch):\n" + second.content
    )


def test_first_part_result_carries_its_split_and_no_signature() -> None:
    parts = _pipeline_parts()
    wire = _wire(parts[0])
    assert wire["split_definition"] == {
        "part": 1,
        "part_count": len(parts),
        "next_part_lines": {
            "line_start": parts[1].line_start,
            "line_end": parts[1].line_end,
        },
    }
    assert wire["enclosing_symbol"] == {
        "kind": "function",
        "qualified_name": "flow.pipeline.pipeline",
        "module": "flow.pipeline",
        "function_path": "pipeline",
        "syntax_node_type": "function_definition",
    }


#: A closure inside a method, long enough to split: its continuation parts
#: belong to ``Packer.partition.cut_penalty``, not to the method.
NESTED_SOURCE = (
    "class Packer:\n"
    "    def partition(self, batch):\n"
    "        def cut_penalty(row):\n"
    + "\n\n".join(_group(i, " " * 12) for i in range(3))
    + "\n\n        return cut_penalty\n"
)


def test_nested_continuation_result_reads_as_part_of_the_closure() -> None:
    chunks = chunk_with_ast(NESTED_SOURCE, "src/pack/packer.py", "python", "python")
    parts = [c for c in chunks if c.function_name == "partition.cut_penalty"]
    assert len(parts) >= 2, "the fixture no longer splits; nothing below is tested"
    second = parts[1]
    assert second.signature is not None
    wire = _wire(second)
    assert wire["enclosing_symbol"] == {
        "kind": "nested_function",
        "qualified_name": "pack.packer.Packer.partition.cut_penalty",
        "module": "pack.packer",
        "class_path": "Packer",
        "function_path": "partition.cut_penalty",
        "syntax_node_type": "function_definition",
    }
    expected_split: dict[str, object] = {
        "part": 2,
        "part_count": len(parts),
        "definition_signature": second.signature,
        "previous_part_lines": {
            "line_start": parts[0].line_start,
            "line_end": parts[0].line_end,
        },
    }
    if len(parts) > 2:
        expected_split["next_part_lines"] = {
            "line_start": parts[2].line_start,
            "line_end": parts[2].line_end,
        }
    assert wire["split_definition"] == expected_split
    assert _nulls(wire) == []
