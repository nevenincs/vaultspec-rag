"""The check that decides whether a persisted ranking-gate index may be reused.

A reused index is only as trustworthy as this check: a stale point it waved
through would score the ranking gates against vectors or payloads the current
code no longer produces. Each scenario here builds a small real index through
the production rebuild, confirms the check accepts it as built, then damages
one stored point the way a code or model change would and requires the check
to name that exact damage.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from ...progress import NullProgressReporter
from ..corpus import build_synthetic_vault
from ._frozen_corpus_evidence import stored_index_mismatch

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from ..._store_models import VaultChunk
    from ...embeddings import EmbeddingModel
    from ...store_runtime import VaultStore

pytestmark = pytest.mark.integration


@pytest.fixture
def built_root(
    tmp_path: Path,
    embedding_model: EmbeddingModel,
) -> Iterator[tuple[Path, VaultStore]]:
    """A small vault indexed by the production rebuild, its store left open."""
    from ... import VaultIndexer
    from ...store_runtime import VaultStore

    build_synthetic_vault(tmp_path, n_docs=4, seed=31)
    store = VaultStore(tmp_path)
    VaultIndexer(tmp_path, embedding_model, store).full_index(
        reporter=NullProgressReporter()
    )
    try:
        yield tmp_path, store
    finally:
        store.close()


def _stored_chunk(root: Path, store: VaultStore) -> VaultChunk:
    """Return the first expected chunk, carrying the vectors stored for it."""
    from ._frozen_corpus_evidence import _expected_chunks

    chunk = sorted(_expected_chunks(root), key=lambda item: item.point_key)[0]
    point = store.retrieve_donor_points(store.TABLE_NAME, [chunk.point_key])[
        chunk.point_key
    ]
    chunk.vector = list(point.dense)
    chunk.sparse_indices = list(point.sparse_indices or [])
    chunk.sparse_values = list(point.sparse_values or [])
    return chunk


def test_a_fresh_production_build_is_accepted(
    built_root: tuple[Path, VaultStore],
    embedding_model: EmbeddingModel,
) -> None:
    root, store = built_root
    assert stored_index_mismatch(root, store, embedding_model) is None


def test_a_stored_vector_the_model_no_longer_produces_is_refused(
    built_root: tuple[Path, VaultStore],
    embedding_model: EmbeddingModel,
) -> None:
    root, store = built_root
    chunk = _stored_chunk(root, store)
    # Negating keeps the vector well-formed and unit-length while making it
    # the opposite of what re-encoding yields - what a swapped model or
    # prompt looks like to the stored point. Every chunk of this small corpus
    # is in the re-encoded sample.
    chunk.vector = [-value for value in chunk.vector]
    store.upsert_document_chunks([chunk], write_policy=None)

    mismatch = stored_index_mismatch(root, store, embedding_model)

    assert mismatch is not None
    assert mismatch.startswith(f"dense vector of {chunk.point_key} re-encodes")


def test_a_payload_the_chunker_no_longer_produces_is_refused(
    built_root: tuple[Path, VaultStore],
    embedding_model: EmbeddingModel,
) -> None:
    root, store = built_root
    chunk = _stored_chunk(root, store)
    store.overwrite_vault_chunk_payloads(
        [replace(chunk, section=f"{chunk.section} (stale)")],
        write_policy=None,
    )

    mismatch = stored_index_mismatch(root, store, embedding_model)

    assert mismatch == f"point {chunk.point_key} payload differs in ['section']"


def test_a_point_the_chunker_no_longer_produces_is_refused(
    built_root: tuple[Path, VaultStore],
    embedding_model: EmbeddingModel,
) -> None:
    root, store = built_root
    built = store.count()
    chunk = _stored_chunk(root, store)
    store.upsert_document_chunks(
        [replace(chunk, ordinal=chunk.chunk_count, doc_content=None)],
        write_policy=None,
    )

    mismatch = stored_index_mismatch(root, store, embedding_model)

    assert mismatch == (
        f"store holds {built + 1} points, current chunker yields {built}"
    )
