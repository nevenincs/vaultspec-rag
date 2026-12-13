"""A code chunk's scope reaches the store, the embedding input and results.

The chunker's attribution is tested on its own; these follow the three
scope fields from a chunked file through every hop that carries them.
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
