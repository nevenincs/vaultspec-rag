"""The sparse encode plan fits the device the first time.

A sparse token costs a vocabulary-wide activation, so a token budget sized for
a dense encoder overcommits the card. The OOM recovery then halves its way
down on every cold build, discarding forwards and flushing the allocator
cache each time. These tests run the real model: the planned per-token cost
must cover what a forward actually allocates, and a cold build of a real
corpus must plan buckets that never need that recovery.
"""

from __future__ import annotations

import gc
import logging
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from ...embeddings import EmbeddingModel

pytestmark = [pytest.mark.integration, pytest.mark.cuda]


@pytest.mark.parametrize(
    ("rows", "words"),
    [
        pytest.param(1, 400, id="one-full-row"),
        pytest.param(8, 400, id="full-bucket"),
        pytest.param(8, 40, id="short-rows"),
    ],
)
def test_planned_sparse_cost_covers_a_real_forward_peak(
    embedding_model: EmbeddingModel,
    rows: int,
    words: int,
) -> None:
    """A bucket reserves no more than the planner charges for it.

    Reserved memory is what the allocator's per-process fraction counts, so
    it is the peak that decides an OOM; tensors freed mid-forward leave
    blocks behind that the next allocation cannot always reuse. The shapes
    are the ones the backbone's share was measured on: a lone full-length
    row leaves the most per position, and short rows the most for their
    length.
    """
    import torch

    from ..._sparse_encoder import sparse_activation_bytes_per_token

    adapter = embedding_model._require_sparse_model()
    texts = [" ".join(f"w{row}x{word}" for word in range(words)) for row in range(rows)]
    prepared = adapter.prepare(texts, kind="document")
    positions = prepared[0].numel()

    torch.cuda.synchronize()
    torch.cuda.empty_cache()
    before = torch.cuda.memory_reserved()
    torch.cuda.reset_peak_memory_stats()
    output = adapter.forward(prepared)
    torch.cuda.synchronize()
    peak = torch.cuda.max_memory_reserved() - before
    del output

    planned = positions * sparse_activation_bytes_per_token()
    # Fails when part of the reserved peak goes unpriced. Charging the 3.25
    # vocabulary-wide copies a forward holds allocated, rather than what it
    # reserves, falls short by nearly a whole copy. Dropping the backbone's
    # share fails every shape here, by 40 to 58 KiB per position.
    assert peak <= planned, (
        f"a {tuple(prepared[0].shape)} forward reserved {peak} bytes at its "
        f"peak, above the {planned} the planner charges for it"
    )


@pytest.fixture
def cold_model() -> Iterator[EmbeddingModel]:
    """A model stack as a fresh process loads it: no ceiling learned yet.

    The session's shared model may already carry a ceiling an earlier test
    taught it, and that would plan small buckets whatever the estimate said.
    """
    from ...embeddings import EmbeddingModel

    model = EmbeddingModel()
    try:
        yield model
    finally:
        accelerator = model._accelerator
        del model
        gc.collect()
        accelerator.release_cache()


@pytest.mark.timeout(1800)
def test_a_cold_frozen_corpus_build_never_replans(
    tmp_path: Path,
    cold_model: EmbeddingModel,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from ... import VaultIndexer
    from ...progress import NullProgressReporter
    from ...store_runtime import VaultStore
    from ._frozen_corpus_evidence import _copy_real_vault_corpus

    documents = _copy_real_vault_corpus(tmp_path)
    store = VaultStore(tmp_path)
    try:
        with caplog.at_level(logging.WARNING, logger="vaultspec_rag.embeddings"):
            result = VaultIndexer(tmp_path, cold_model, store).full_index(
                reporter=NullProgressReporter()
            )
    finally:
        store.close()

    assert result.total == documents
    replans = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Accelerator OOM during")
    ]
    # Fails with the old estimate: the configured sparse budget alone plans
    # buckets that OOM and replan twice on this corpus.
    assert replans == []
