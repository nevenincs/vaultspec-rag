"""A code chunk's scope reaches the store, the embedding input and results.

The chunker's attribution is tested on its own; these follow the scope,
signature and part fields from a chunked file through every hop that
carries them.
"""

from __future__ import annotations

import pytest

from .._store_models import _code_chunk_payload
from ..indexer._chunk_worker import chunk_with_ast
from ..indexer._slicing import code_embed_text
from ..search._result_shaping import map_codebase_results
from ..server._models import SearchResultItem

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


def test_search_result_and_wire_form_carry_the_module_path() -> None:
    payload = dict(_code_chunk_payload(_method_chunk()))
    payload["id"] = payload["chunk_id"]
    [result] = map_codebase_results([payload])
    assert (result.module_path, result.class_name, result.function_name) == (
        "motors.engine",
        "Engine",
        "start",
    )
    wire = SearchResultItem.serialize(result)
    assert (wire["module_path"], wire["class_name"], wire["function_name"]) == (
        "motors.engine",
        "Engine",
        "start",
    )


def _group(index: int) -> str:
    return "\n".join(
        f"    step_{index}_{row} = transform(batch, stage={index}, "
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


def test_search_result_and_wire_form_carry_signature_and_parts() -> None:
    parts = _pipeline_parts()
    payload = dict(_code_chunk_payload(parts[0]))
    payload["id"] = payload["chunk_id"]
    [result] = map_codebase_results([payload])
    expected = (None, 1, len(parts), None, f"{parts[1].line_start}-{parts[1].line_end}")
    assert (
        result.signature,
        result.part,
        result.part_count,
        result.previous_part,
        result.next_part,
    ) == expected
    wire = SearchResultItem.serialize(result)
    assert (
        wire["signature"],
        wire["part"],
        wire["part_count"],
        wire["previous_part"],
        wire["next_part"],
    ) == expected
