"""Points encoded under other model weights are never reused as current.

A model keeps its repository name when it is moved to another commit, and
the vectors the two commits produce for one text differ. An incremental run
that trusted the publication proof across such a move would leave the index
mixing vectors from two versions of the model, with nothing to show for it.
These tests index real content with the session's real GPU model, move only
the configured dense commit, and require the next incremental run to refuse
the stored points until an explicit rebuild has re-encoded them. Search
keeps answering from the stored index in the meantime: the refusal stops the
index being extended, not read.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

import pytest

from ... import VaultIndexer, VaultSearcher
from ..._job_errors import JobError, JobErrorKind
from ..._operator_commands import IndexCommandOptions, index_command
from ..._source_types import PublicSourceType
from ...config._settings import get_config
from ...indexer import CodebaseIndexer
from ...progress import NullProgressReporter
from ...store_runtime import VaultStore
from ..corpus import build_synthetic_vault
from ._index_job_control_support import _write_code_files

if TYPE_CHECKING:
    from pathlib import Path

    from sentence_transformers import CrossEncoder

    from ...embeddings import EmbeddingModel

pytestmark = pytest.mark.integration

# A well-formed commit id the pinned dense model is not loaded at. Only the
# recorded identity changes: the loaded weights stay the session's model, so
# the refusal can come from nothing but the recorded commit.
_MOVED_DENSE_REVISION = "0123456789abcdef0123456789abcdef01234567"


def _settings(model: EmbeddingModel) -> dict[str, Any]:
    return {
        "data_dir": ".proof-model-revision",
        "embedding_dimension": model.dimension,
        "index_chunk_workers": 2,
        "qdrant_url": None,
        "sparse_enabled": False,
    }


def _rebuild_remedy(source: PublicSourceType) -> str:
    return index_command(source, IndexCommandOptions(rebuild=True))


def _move_dense_revision(model: EmbeddingModel) -> None:
    settings = _settings(model)
    settings["embedding_model_revision"] = _MOVED_DENSE_REVISION
    get_config(settings)


def test_code_incremental_refuses_points_encoded_at_another_dense_revision(
    clean_config: None,
    embedding_model: EmbeddingModel,
    tmp_path: Path,
) -> None:
    del clean_config
    get_config(_settings(embedding_model))
    _write_code_files(tmp_path, 6, "revision")

    with VaultStore(tmp_path, embedding_dim=embedding_model.dimension) as store:
        indexer = CodebaseIndexer(
            tmp_path,
            embedding_model,
            store,
            options=CodebaseIndexer.Options(gpu_lock=threading.Lock()),
        )
        published = indexer.full_index(
            clean=True,
            reporter=NullProgressReporter(),
            preflight=indexer.preflight_content(),
        )
        assert published.added > 0

        # Control: unchanged weights reuse the stored points without encoding.
        unchanged = indexer.incremental_index(
            reporter=NullProgressReporter(),
            preflight=indexer.preflight_content(),
        )
        assert unchanged.added == 0

        _move_dense_revision(embedding_model)
        # Binds the dense commit into the proof's embedding identity: with the
        # revision left out of the recorded model identity, the moved commit
        # matches the stored proof and this run reuses the old vectors.
        with pytest.raises(JobError) as refusal:
            indexer.incremental_index(
                reporter=NullProgressReporter(),
                preflight=indexer.preflight_content(),
            )
        assert refusal.value.error_kind is JobErrorKind.FULL_REINDEX_REQUIRED
        assert _rebuild_remedy(PublicSourceType.CODE) in str(refusal.value)

        rebuilt = indexer.full_index(
            clean=True,
            reporter=NullProgressReporter(),
            preflight=indexer.preflight_content(),
        )
        assert rebuilt.added == published.added
        current = indexer.incremental_index(
            reporter=NullProgressReporter(),
            preflight=indexer.preflight_content(),
        )
        assert current.added == 0


def test_vault_incremental_refuses_points_encoded_at_another_dense_revision(
    clean_config: None,
    embedding_model: EmbeddingModel,
    shared_reranker: CrossEncoder,
    tmp_path: Path,
) -> None:
    del clean_config
    get_config(_settings(embedding_model))
    build_synthetic_vault(tmp_path, n_docs=6, seed=811)

    gpu_lock = threading.Lock()
    with VaultStore(tmp_path, embedding_dim=embedding_model.dimension) as store:
        indexer = VaultIndexer(tmp_path, embedding_model, store, gpu_lock=gpu_lock)
        published = indexer.full_index(reporter=NullProgressReporter())
        assert published.total > 0

        # Control: unchanged weights reuse the stored points without encoding.
        unchanged = indexer.incremental_index(reporter=NullProgressReporter())
        assert unchanged.added == 0

        _move_dense_revision(embedding_model)
        # Binds the dense commit into the proof's embedding identity: with the
        # revision left out of the recorded model identity, the moved commit
        # matches the stored proof and this run reuses the old vectors.
        with pytest.raises(JobError) as refusal:
            indexer.incremental_index(reporter=NullProgressReporter())
        assert refusal.value.error_kind is JobErrorKind.FULL_REINDEX_REQUIRED
        assert _rebuild_remedy(PublicSourceType.VAULT) in str(refusal.value)

        # The refused index still answers queries until the rebuild runs.
        searcher = VaultSearcher(
            tmp_path,
            embedding_model,
            store,
            gpu_lock=gpu_lock,
            reranker=shared_reranker,
        )
        served = searcher.search_vault("architecture decision record", top_k=5)
        assert served

        rebuilt = indexer.full_index(reporter=NullProgressReporter())
        assert rebuilt.total == published.total
        current = indexer.incremental_index(reporter=NullProgressReporter())
        assert current.added == 0
