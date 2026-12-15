"""Integration tests for VaultStore codebase functionality."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from .conftest import RagComponentsWithManifest


import pytest

from .._job_errors import JobError, JobErrorKind
from .._source_types import PublicSourceType
from .._store_models import CodeChunk
from .._store_writes import StoreWritePolicy
from ..store_runtime import VaultStore

pytestmark = [pytest.mark.integration]


@pytest.fixture
def tmp_vault_store(tmp_path: Path) -> Generator[VaultStore]:
    """Fixture for a temporary VaultStore."""
    store = VaultStore(tmp_path)
    yield store
    store.close()


class TestStoreCodebase:
    """Tests for codebase-specific store operations using real embeddings."""

    def test_ensure_code_table(self, tmp_vault_store: VaultStore) -> None:
        """ensure_code_table should create the codebase_docs collection."""
        tmp_vault_store.ensure_code_table()
        assert tmp_vault_store._client is not None
        assert tmp_vault_store._client.collection_exists(
            tmp_vault_store.CODE_TABLE_NAME,
        )

    def test_upsert_code_chunks(
        self,
        tmp_vault_store: VaultStore,
        rag_components: RagComponentsWithManifest,
    ) -> None:
        """upsert_code_chunks should add and retrieve chunks."""
        model = rag_components["model"]
        text = "print('hello')"
        vector = cast(
            "list[float]",
            model.encode_documents_on_device([text])[0].cpu().numpy().tolist(),
        )
        sparse = model.encode_documents_sparse([text])[0]
        chunks = [
            CodeChunk(
                id="src/main.py:1-10",
                path="src/main.py",
                language="python",
                content=text,
                line_start=1,
                line_end=10,
                vector=vector,
                sparse_indices=list(sparse.indices),
                sparse_values=list(sparse.values),
            ),
        ]
        tmp_vault_store.upsert_code_chunks(chunks, write_policy=None)
        assert tmp_vault_store.count_code() == 1

        ids = tmp_vault_store.get_all_code_ids()
        assert "src/main.py:1-10" in ids

    def test_upsert_code_chunks_applies_write_policy_before_mutation(
        self,
        tmp_vault_store: VaultStore,
    ) -> None:
        """The public store path must propagate an expired write policy."""
        tmp_vault_store.ensure_code_table()
        deadline = time.monotonic() + 0.25
        policy = StoreWritePolicy(
            remaining_seconds=lambda: deadline - time.monotonic(),
            wait=time.sleep,
            admit_write=lambda: None,
        )
        chunk = CodeChunk(
            id="src/deadline.py:1-1",
            path="src/deadline.py",
            language="python",
            content="deadline_guard = True",
            line_start=1,
            line_end=1,
            vector=[0.0] * 1024,
        )

        with pytest.raises(JobError) as caught:
            tmp_vault_store.upsert_code_chunks([chunk], write_policy=policy)

        assert caught.value.error_kind is JobErrorKind.NO_PROGRESS_TIMEOUT
        assert tmp_vault_store.count_code() == 0

    def test_build_code_filter(self) -> None:
        """_build_code_filter should build correct Qdrant filter for codebase."""
        from qdrant_client import models

        filters = {"language": "python", "path": "src/indexer.py"}
        result = VaultStore._build_code_filter(filters)
        assert result is not None
        assert isinstance(result, models.Filter)
        assert isinstance(result.must, list)
        assert len(result.must) == 2
        # Keys alone leave the values unasserted, and a filter built on the
        # right keys with the wrong values is well-formed, pushed down, and
        # silently wrong. Pin both halves.
        assert {
            (cond.key, cond.match.value)
            for cond in result.must
            if isinstance(cond, models.FieldCondition)
            and isinstance(cond.match, models.MatchValue)
        } == {("language", "python"), ("path", "src/indexer.py")}

    def test_build_code_filter_exclude_domains_must_not(self) -> None:
        """exclude_domains becomes a must_not MatchAny on the domain field."""
        from qdrant_client import models

        result = VaultStore._build_code_filter(
            None, exclude_domains=["tests", "worktree"]
        )
        assert result is not None
        assert result.must is None
        assert isinstance(result.must_not, list)
        assert len(result.must_not) == 1
        cond = result.must_not[0]
        assert isinstance(cond, models.FieldCondition)
        assert cond.key == "domain"
        assert isinstance(cond.match, models.MatchAny)
        assert set(cond.match.any) == {"tests", "worktree"}

    def test_build_code_filter_only_domains_must(self) -> None:
        """only_domains becomes a must MatchAny on the domain field."""
        from qdrant_client import models

        result = VaultStore._build_code_filter(None, only_domains=["prod"])
        assert result is not None
        assert isinstance(result.must, list)
        cond = result.must[0]
        assert isinstance(cond, models.FieldCondition)
        assert cond.key == "domain"
        assert isinstance(cond.match, models.MatchAny)
        assert list(cond.match.any) == ["prod"]

    def test_build_code_filter_none_without_any_filter(self) -> None:
        """No filters and no domain constraints yields None."""
        assert VaultStore._build_code_filter(None) is None

    def test_delete_code_publication_points(
        self,
        tmp_vault_store: VaultStore,
        rag_components: RagComponentsWithManifest,
    ) -> None:
        """Deleting code publication points removes code chunks by ID."""
        model = rag_components["model"]
        text = "test"
        vector = cast(
            "list[float]",
            model.encode_documents_on_device([text])[0].cpu().numpy().tolist(),
        )
        sparse = model.encode_documents_sparse([text])[0]
        chunks = [
            CodeChunk(
                id="test.py:1-5",
                path="test.py",
                language="python",
                content=text,
                line_start=1,
                line_end=5,
                vector=vector,
                sparse_indices=list(sparse.indices),
                sparse_values=list(sparse.values),
            ),
        ]
        tmp_vault_store.upsert_code_chunks(chunks, write_policy=None)
        assert tmp_vault_store.count_code() == 1

        tmp_vault_store.delete_publication_points(
            PublicSourceType.CODE, ["test.py:1-5"]
        )
        assert tmp_vault_store.count_code() == 0

    def test_build_code_filter_path_scope_pushdown(self) -> None:
        """A resolved path scope narrows the query itself, both ways round."""
        from qdrant_client import models

        result = VaultStore._build_code_filter(
            None,
            within_paths=["src/a.py", "src/b.py"],
            outside_paths=["src/b_test.py"],
        )
        assert result is not None
        assert isinstance(result.must, list)
        assert isinstance(result.must_not, list)
        [within] = result.must
        [outside] = result.must_not
        assert isinstance(within, models.FieldCondition)
        assert isinstance(outside, models.FieldCondition)
        assert within.key == outside.key == "path"
        assert isinstance(within.match, models.MatchAny)
        assert isinstance(outside.match, models.MatchAny)
        assert list(within.match.any) == ["src/a.py", "src/b.py"]
        assert list(outside.match.any) == ["src/b_test.py"]

    def test_codebase_paths_lists_each_indexed_path_once(
        self,
        tmp_vault_store: VaultStore,
        rag_components: RagComponentsWithManifest,
    ) -> None:
        """The path listing a path filter resolves against is exact and bounded."""
        model = rag_components["model"]
        text = "def run(): pass"
        vector = cast(
            "list[float]",
            model.encode_documents_on_device([text])[0].cpu().numpy().tolist(),
        )
        sparse = model.encode_documents_sparse([text])[0]
        chunks = [
            CodeChunk(
                id=f"{path}:{start}-{start + 4}",
                path=path,
                language="python",
                content=text,
                line_start=start,
                line_end=start + 4,
                vector=vector,
                sparse_indices=list(sparse.indices),
                sparse_values=list(sparse.values),
            )
            for path, start in (
                ("src/a.py", 1),
                ("src/a.py", 10),
                ("tests/test_a.py", 1),
            )
        ]
        tmp_vault_store.upsert_code_chunks(chunks, write_policy=None)

        assert sorted(tmp_vault_store.codebase_paths(10) or ()) == [
            "src/a.py",
            "tests/test_a.py",
        ]
        # A listing that reaches the limit may be cut off, so it is not trusted
        # as the whole population.
        assert tmp_vault_store.codebase_paths(2) is None
