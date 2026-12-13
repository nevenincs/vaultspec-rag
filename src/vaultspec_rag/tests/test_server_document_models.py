"""Public model coverage for document-native service results."""

from __future__ import annotations

import pytest

from ..search._models import (
    DocumentExtraction,
    DocumentSearchResult,
    NativeLocator,
    ResultLocation,
    ResultText,
)

pytestmark = pytest.mark.unit


def test_document_search_result_serializes_without_losing_native_fields() -> None:
    result = DocumentSearchResult(
        id="chunk-1",
        title="Guide",
        score=0.8,
        location=ResultLocation(
            path="manuals/guide.bin",
            section="Setup",
            native_locator=NativeLocator(kind="page", value=4),
        ),
        text=ResultText(
            preview_excerpt="setup", indexed_chunk_text="setup the whole chunk"
        ),
        extraction=DocumentExtraction(
            extractor_id="extractor",
            extractor_version="2",
            document_metadata={"owner": "docs"},
            unit_metadata={"language": "en"},
        ),
        rerank_text="setup the whole chunk",
    )
    payload = result.model_dump(mode="json")
    assert payload["source"] == "document"
    assert payload["text"]["indexed_chunk_text"] == "setup the whole chunk"
    # An absent range end is left out, never sent as null.
    assert payload["location"] == {
        "path": "manuals/guide.bin",
        "section": "Setup",
        "native_locator": {"kind": "page", "value": 4},
    }
    assert payload["extraction"] == {
        "extractor_id": "extractor",
        "extractor_version": "2",
        "document_metadata": {"owner": "docs"},
        "unit_metadata": {"language": "en"},
    }
    assert "rerank_text" not in payload
    assert "vault_record" not in payload
    assert "enclosing_symbol" not in payload
