"""Unit tests for the search-quality backlog fixes.

Vault result paths are project-root-relative: they carry the docs prefix.
"""

from typing import ClassVar

import pytest

from ..search._searcher import _join_doc_path


class TestVaultDocPath:
    pytestmark: ClassVar = [pytest.mark.unit]

    def test_prepends_docs_prefix(self):
        assert _join_doc_path(".vault", "research/foo.md") == ".vault/research/foo.md"

    def test_idempotent_when_prefix_present(self):
        assert (
            _join_doc_path(".vault", ".vault/research/foo.md")
            == ".vault/research/foo.md"
        )

    def test_normalises_backslashes(self):
        assert _join_doc_path(".vault", "research\\foo.md") == ".vault/research/foo.md"

    def test_empty_prefix_passes_through(self):
        assert _join_doc_path("", "research/foo.md") == "research/foo.md"

    def test_result_still_ends_with_extension(self):
        assert _join_doc_path(".vault", "adr/x.md").endswith(".md")
