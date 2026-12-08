"""A vault scan resolves workspace configuration once, not once per document.

Core's ``get_doc_type`` and its corpus containment check each resolve the
workspace configuration when no read scope is pinned, which costs a store
lookup and a round of path validation per document. The indexer and the CLI
dry-run pin that resolution for the whole run instead, and the pool threads
that prepare and hash documents must inherit the pin.

A missing pin changes no result, only the cost, so these tests assert both:
the enumeration and the stored documents are exactly what the unpinned
per-document path produces, and the number of configuration resolutions does
not grow with the number of documents.

Real CLI, real GPU and real Qdrant; resolutions are counted by observing the
real core function with ``sys.monitoring``, not by replacing it.
"""

from __future__ import annotations

import contextlib
import json
import sys
from typing import TYPE_CHECKING

import pytest
from vaultspec_core.config import config as core_config
from vaultspec_core.config import reset_config
from vaultspec_core.vaultcore import get_doc_type, scan_vault

from ...progress import NullProgressReporter
from ...synthetic import build_synthetic_vault
from .._cli_helpers import app, runner
from .._config_fixtures import reset_config as reset_rag_config
from .._scaffold import make_workspace
from .._store_fixtures import get_all_ids

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from ...embeddings import EmbeddingModel


class _ResolutionCounter:
    calls = 0


@contextlib.contextmanager
def _count_config_resolutions() -> Generator[_ResolutionCounter]:
    """Count unpinned core configuration resolutions, across every thread.

    Core validates the configured roots on every ``get_config`` call that is
    not served by a pinned read scope, and only then, so entries into that
    validation are exactly the resolutions a scope would have absorbed.
    """
    monitoring = sys.monitoring
    tool = next(
        candidate for candidate in range(6) if monitoring.get_tool(candidate) is None
    )
    code = core_config._validate_config_roots.__code__
    counter = _ResolutionCounter()

    def on_start(started: object, _offset: int) -> None:
        if started is code:
            counter.calls += 1

    monitoring.use_tool_id(tool, "vault-scan-config-resolutions")
    try:
        monitoring.register_callback(tool, monitoring.events.PY_START, on_start)
        monitoring.set_local_events(tool, code, monitoring.events.PY_START)
        yield counter
    finally:
        monitoring.set_local_events(tool, code, 0)
        monitoring.register_callback(tool, monitoring.events.PY_START, None)
        monitoring.free_tool_id(tool)


def _unpinned_enumeration(root: Path) -> list[Path]:
    """The typed corpus as the per-document core path reports it."""
    return [path for path in scan_vault(root) if get_doc_type(path, root) is not None]


def _dry_run_vault(root: Path) -> tuple[list[str], int]:
    with _count_config_resolutions() as counter:
        result = runner.invoke(
            app,
            [
                "--target",
                str(root),
                "index",
                "--type",
                "vault",
                "--dry-run",
                "--dry-run-limit",
                "100000",
                "--json",
            ],
        )
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"]
    assert data["truncated"] is False
    return data["files"], counter.calls


@pytest.mark.unit
def test_vault_dry_run_lists_the_core_corpus_resolving_config_once(
    tmp_path: Path,
) -> None:
    """Mutation that drives this red: drop the ``corpus_read_scope`` around the
    loop in ``cli/_index.py::_scan_dry_run_vault``. The listing still matches,
    but the resolution assertion fails with ``{6: 22, 60: 130}``: two more
    resolutions per extra document, because every ``get_doc_type`` and every
    containment check resolves afresh.
    """
    counts: dict[int, int] = {}
    for n_docs in (6, 60):
        root = tmp_path / f"vault-{n_docs}"
        root.mkdir()
        make_workspace(root)
        reset_config()
        reset_rag_config()
        build_synthetic_vault(root, n_docs=n_docs, seed=7)
        expected = [
            path.relative_to(root).as_posix() for path in _unpinned_enumeration(root)
        ]
        assert len(expected) == n_docs

        files, counts[n_docs] = _dry_run_vault(root)

        assert files == expected
    # Resolutions are per run: a vault ten times larger costs none extra.
    assert counts[60] == counts[6], counts


@pytest.mark.integration
@pytest.mark.timeout(600)
def test_vault_index_stores_the_core_corpus_resolving_config_once(
    embedding_model: EmbeddingModel, tmp_path: Path
) -> None:
    """Mutation that drives this red: drop ``contextvars.copy_context().run``
    from the ``prepare_document`` submit in
    ``indexer/_vault_incremental.py::_fill_document_window``. The stored
    documents still match, but the resolution assertion fails with
    ``{6: (7, 1), 36: (37, 1)}``: every pool thread re-resolves configuration
    once per document it prepares.
    """
    from ... import VaultIndexer, prepare_document
    from ...store_runtime import VaultStore

    resolutions: dict[int, tuple[int, int]] = {}
    for n_docs in (6, 36):
        root = tmp_path / f"vault-{n_docs}"
        root.mkdir()
        make_workspace(root)
        reset_config()
        reset_rag_config()
        build_synthetic_vault(root, n_docs=n_docs, seed=11)
        expected = [
            prepare_document(path, root) for path in _unpinned_enumeration(root)
        ]
        expected_ids = {doc.id for doc in expected if doc is not None}
        expected_types = {doc.doc_type for doc in expected if doc is not None}
        assert len(expected_ids) == n_docs

        store = VaultStore(root)
        try:
            indexer = VaultIndexer(root, embedding_model, store)
            with _count_config_resolutions() as full:
                result = indexer.full_index(reporter=NullProgressReporter())
            assert result.added == n_docs

            assert get_all_ids(store) == expected_ids
            assert store._scroll_all_ids(store.TABLE_NAME, "doc_type") == expected_types

            with _count_config_resolutions() as incremental:
                unchanged = indexer.incremental_index(reporter=NullProgressReporter())
            assert (unchanged.added, unchanged.updated, unchanged.removed) == (0, 0, 0)
            assert get_all_ids(store) == expected_ids
        finally:
            store.close()
        resolutions[n_docs] = (full.calls, incremental.calls)

    # Neither a rebuild nor a reconcile pays a resolution per document.
    assert resolutions[36] == resolutions[6], resolutions
