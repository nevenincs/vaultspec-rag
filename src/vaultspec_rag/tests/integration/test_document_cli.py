"""Real CLI coverage for the closed source-domain adapter surface."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, cast

import pytest

from ..._search_state import SearchReasonCode
from ...indexer._preprocess_config import PREPROCESS_CONFIG_FILENAME
from .._cli_helpers import app, runner
from .._scaffold import make_workspace

if TYPE_CHECKING:
    from pathlib import Path

    from ..._source_types import IndexSource


def _route_documents(root: Path) -> None:
    (root / PREPROCESS_CONFIG_FILENAME).write_text(
        """
version = 2

[[rule]]
pattern = "*.bin"
command = "extract {path}"
target = "document"
extractor_version = "1"
""",
        encoding="utf-8",
    )


@pytest.mark.unit
def test_document_and_combined_dry_runs_are_bounded_and_disjoint(
    tmp_path: Path,
) -> None:
    root = make_workspace(tmp_path)
    _route_documents(root)
    (root / "alpha.py").write_text("print('code')\n", encoding="utf-8")
    (root / "first.bin").write_bytes(b"first")
    (root / "second.bin").write_bytes(b"second")
    adr = root / ".vault" / "adr" / "preview.md"
    adr.parent.mkdir(parents=True, exist_ok=True)
    adr.write_text("# Vault preview\n", encoding="utf-8")

    document = runner.invoke(
        app,
        [
            "--target",
            str(root),
            "index",
            "--type",
            "document",
            "--dry-run",
            "--dry-run-limit",
            "1",
            "--json",
        ],
    )
    assert document.exit_code == 0, document.output
    document_data = json.loads(document.output)["data"]
    assert document_data["count"] == 2
    assert document_data["files"] == ["first.bin"]
    assert document_data["truncated"] is True
    assert document_data["sources"]["code"] == {"count": 0, "files": []}
    assert document_data["sources"]["document"]["count"] == 2
    assert document_data["sources"]["document"]["files"] == ["first.bin"]

    combined = runner.invoke(
        app,
        [
            "--target",
            str(root),
            "index",
            "--type",
            "combined",
            "--dry-run",
            "--dry-run-limit",
            "1",
            "--json",
        ],
    )
    assert combined.exit_code == 0, combined.output
    combined_data = json.loads(combined.output)["data"]
    assert combined_data["count"] == 4
    assert combined_data["sources"]["code"] == {
        "count": 1,
        "files": ["alpha.py"],
    }
    assert combined_data["sources"]["document"]["count"] == 2
    assert combined_data["sources"]["vault"] == {
        "count": 1,
        "files": [".vault/adr/preview.md"],
        "truncated": False,
    }
    assert "alpha.py" not in combined_data["sources"]["document"]["files"]


@pytest.mark.unit
@pytest.mark.parametrize("command", ["index", "search", "clean"])
def test_unknown_source_type_is_a_structured_usage_error(
    tmp_path: Path,
    command: str,
) -> None:
    root = make_workspace(tmp_path)
    if command == "index":
        args = ["index", "--type", "mystery", "--dry-run", "--json"]
    elif command == "search":
        args = ["search", "query", "--type", "mystery", "--json"]
    else:
        args = ["clean", "mystery", "--yes", "--json"]
    result = runner.invoke(app, ["--target", str(root), *args])
    assert result.exit_code == 2, result.output
    envelope = json.loads(result.output)
    assert envelope["ok"] is False
    assert envelope["error"] == "unknown_source_type"
    assert envelope["received"] == "mystery"
    assert envelope["allowed"] == ["vault", "code", "document", "combined"]


@pytest.mark.unit
def test_legacy_docs_alias_remains_vault_not_document(tmp_path: Path) -> None:
    root = make_workspace(tmp_path)
    adr = root / ".vault" / "adr" / "preview.md"
    adr.parent.mkdir(parents=True, exist_ok=True)
    adr.write_text("# Vault preview\n", encoding="utf-8")
    result = runner.invoke(
        app,
        ["--target", str(root), "index", "--type", "docs", "--dry-run", "--json"],
    )
    assert result.exit_code == 0, result.output
    sources = json.loads(result.output)["data"]["sources"]
    assert sources["vault"]["files"] == [".vault/adr/preview.md"]
    assert sources["document"]["count"] == 0


# Local search claims the GPU first: beside a resident service that owns it
# the search is refused before any index is read, so the model-free answer
# asserted here is only reachable from the lane that borrows the GPU.
@pytest.mark.cuda
@pytest.mark.parametrize("source", ["document", "combined"])
def test_empty_document_and_combined_search_are_real_model_free_cli_calls(
    tmp_path: Path,
    source: str,
) -> None:
    root = make_workspace(tmp_path)
    result = runner.invoke(
        app,
        [
            "--target",
            str(root),
            "search",
            "query",
            "--type",
            source,
            "--allow-fallback",
            "--json",
        ],
    )
    assert result.exit_code == 1, result.output
    envelope = json.loads(result.output)
    assert envelope["ok"] is False
    assert envelope["error"] == "index_unavailable"
    assert "results" not in envelope
    assert "data" not in envelope
    assert envelope["retryable"] is False
    state = envelope["index_state"]
    assert state["source"] == source
    assert state["indexed_count"] == 0
    assert state["requested_target_root"] == str(root)
    assert state["indexed_target_root"] == str(root)
    assert state["target_matches"] is True
    assert state["status"] == "missing"
    integrity = state["index_integrity"]
    assert integrity["verdict"] == "unverifiable"
    assert integrity["reason"] == "proof_missing"
    assert integrity["live_count"] == 0

    expected_sources = (
        ["vault", "code", "document"] if source == "combined" else [source]
    )
    readiness = envelope["readiness"]
    facts = cast("list[dict[str, object]]", readiness["sources"])
    assert [fact["source"] for fact in facts] == expected_sources
    for fact in facts:
        assert fact["availability"] == "unavailable"
        assert fact["index_freshness"] == "unverifiable"
        assert fact["reason_code"] == SearchReasonCode.INDEX_NOT_BUILT.value
        assert fact["absence_authority"] == "non_authoritative"
        assert fact["retryable"] is False
        assert fact["evidence"] == []
        generation = cast("dict[str, object]", fact["generation"])
        assert generation == {}
        assert fact["remediation"] == SearchReasonCode.INDEX_NOT_BUILT.remediation(
            source=cast("IndexSource", fact["source"]), port=None, target=str(root)
        )
    aggregate = readiness["aggregate"]
    assert aggregate["availability"] == "unavailable"
    assert aggregate["index_freshness"] == "unverifiable"
    assert aggregate["absence_authority"] == "non_authoritative"
    assert aggregate["source_count"] == len(expected_sources)
    assert aggregate["usable_source_count"] == 0
    assert envelope["message"] == (
        f"{expected_sources[0]} index for {root}: "
        f"{SearchReasonCode.INDEX_NOT_BUILT.label}"
    )
    assert envelope["remediation"] == facts[0]["remediation"]
    if source == "combined":
        domains = envelope["domains"]
        assert set(domains) == set(expected_sources)
        for fact in facts:
            domain = domains[fact["source"]]
            assert domain == {
                "ok": True,
                "results_count": 0,
                "error_kind": None,
                "detail": None,
                "readiness": fact,
            }
            assert domain["ok"] is True
    else:
        assert "domains" not in envelope


@pytest.mark.unit
def test_clean_and_status_expose_document_domain_and_support_profile(
    tmp_path: Path,
) -> None:
    root = make_workspace(tmp_path)
    cleaned = runner.invoke(
        app,
        ["--target", str(root), "clean", "document", "--yes", "--json"],
    )
    assert cleaned.exit_code == 0, cleaned.output
    clean_data = json.loads(cleaned.output)["data"]
    assert clean_data["clean_type"] == "document"
    assert clean_data["source"] == "document"

    status = runner.invoke(app, ["--target", str(root), "status", "--json"])
    assert status.exit_code == 0, status.output
    status_data = json.loads(status.output)["data"]
    assert status_data["document_count"] == 0
    profile = status_data["support_profile"]
    assert set(profile["domains"]) == {"code", "document"}
    for source in ("code", "document"):
        assert set(profile["domains"][source]) == {
            "source_files",
            "source_bytes",
            "generated_chunks",
            "weighted_bytes",
            "extracted_bytes",
            "queue_bytes",
            "rss_bytes",
            "cuda_bytes",
        }
