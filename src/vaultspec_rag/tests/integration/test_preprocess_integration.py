"""End-to-end integration tests for the document-preprocessing hook (#185).

Real GPU + real Qdrant + a real subprocess preprocessor. A binary ``.pdf``
(outside ``LANGUAGE_MAP``) is extracted by a project-supplied command
rule, indexed first-class, and found by hybrid search with its deep-link anchor;
the scoped/incremental path routes a changed binary through the preprocessor;
and a failing preprocessor remains unresolved and retryable rather than
publishing a silently converged gap.

A root's preprocess config is repo-authored code that runs directly with the
operator's privileges and no OS containment, so it runs only once the operator
has approved that root's exact policy. The tests below prove both halves end to
end: an approved hook runs through the local index, its unit is indexed and
searchable with a deep-link anchor to the real source; an unapproved or edited
policy executes nothing; and the ``off`` kill switch skips hooks entirely.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import textwrap
from dataclasses import replace
from typing import TYPE_CHECKING, NamedTuple, TypedDict

import pytest

from ..._source_types import PublicSourceType
from ...config._types import EnvVar
from ...progress import NullProgressReporter
from .._config_fixtures import reset_config
from .._ledger_fixtures import latest_generation
from .._preprocess_approval import approve_preprocess_policy
from .._publication_assertions import published_content_identities
from .._result_factories import preprocessed_of
from .._sqlite_state import assert_sqlite_unchanged, sqlite_contents

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator
    from pathlib import Path

    from sentence_transformers import CrossEncoder

    from ...embeddings import EmbeddingModel
    from ...indexer import CodebaseIndexer
    from ...search._models import SearchResult
    from ...store_runtime import VaultStore
    from ..conftest import RagComponentsWithManifest

pytestmark = [pytest.mark.integration]


def _from_fake_pdf(result: SearchResult) -> bool:
    """Whether the fake PDF preprocessor produced this hit's text."""
    source = result.preprocessed_source
    return source is not None and source.preprocessor_id == "fake-pdf"


@pytest.fixture(autouse=True)
def _preprocess_env(  # pyright: ignore[reportUnusedFunction]
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """Isolate the managed status dir to a per-test tmp path.

    The status dir is relocated so no test touches the operator's real
    ``~/.vaultspec-rag``, and so each test starts with an empty approval
    store: a test that expects a hook to run approves its root first.
    """
    status_key = EnvVar.STATUS_DIR.value
    prev_status = os.environ.get(status_key)
    os.environ[status_key] = str(tmp_path_factory.mktemp("preproc-status"))
    reset_config()
    try:
        yield
    finally:
        if prev_status is None:
            os.environ.pop(status_key, None)
        else:
            os.environ[status_key] = prev_status
        reset_config()


# Emits a two-unit PreprocOutput with recognisable text + page anchors.
_PDF_EXTRACTOR = """
    import json, sys
    src = sys.argv[1]
    print(json.dumps({
        "schema_version": 1,
        "preprocessor_id": "fake-pdf",
        "preprocessor_version": "1.0",
        "source_path": src,
        "units": [
            {"text": "Quarterly revenue projections and margin analysis.",
             "anchor": src + "#page=1",
             "locator": {"kind": "page", "value": 1}},
            {"text": "Appendix: regional sales breakdown by territory.",
             "anchor": src + "#page=2",
             "locator": {"kind": "page", "value": 2}},
        ],
    }))
"""

# Always exits non-zero -> a skip under on_error=skip.
_FAILING_EXTRACTOR = "import sys\nsys.exit(2)\n"


class _PreprocProject(TypedDict):
    code_indexer: CodebaseIndexer
    store: VaultStore
    model: EmbeddingModel
    reranker: CrossEncoder
    root: Path


class _OffHookSetup(NamedTuple):
    """The real indexed state that the preprocess kill-switch must preserve."""

    indexer: CodebaseIndexer
    store: VaultStore
    source: Path
    sentinel: Path
    env_key: str
    previous_env: str | None
    metadata_path: Path
    cache_root: Path
    before_ids: set[str]
    before_path_ids: list[str]
    before_metadata: list[str]
    before_cache: dict[str, bytes]
    root: Path


def _command(script: Path) -> str:
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {{path}}"


def _write_config(root: Path, rules: str) -> None:
    (root / ".vaultragpreprocess.toml").write_text(rules, encoding="utf-8")


def _write_approved_config(root: Path, rules: str) -> None:
    """Write the policy and approve it, as the root's operator would."""
    _write_config(root, rules)
    approve_preprocess_policy(root)


def _file_tree_bytes(root: Path) -> dict[str, bytes]:
    """Snapshot exact files below one bounded test-owned directory."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _sentinel_extractor(root: Path, sentinel: Path) -> Path:
    """Write an extractor that proves execution by creating ``sentinel``.

    Emits a valid single-unit output so an (unexpectedly) executed run also
    indexes cleanly rather than masking itself as a skip.
    """
    script = root / f"extract_{sentinel.stem.lower()}.py"
    script.write_text(
        textwrap.dedent(f"""
            import json, pathlib, sys
            pathlib.Path({str(sentinel)!r}).write_text("executed")
            print(json.dumps({{
                "schema_version": 1, "preprocessor_id": "sentinel",
                "preprocessor_version": "1.0", "source_path": sys.argv[1],
                "units": [{{"text": "sentinel extractor output"}}],
            }}))
        """),
        encoding="utf-8",
    )
    return script


def _prepare_off_hook_setup(
    rag_components: RagComponentsWithManifest,
    tmp_path: Path,
) -> _OffHookSetup:
    """Index one extracted binary and snapshot the state the kill switch retains."""
    from ... import CodebaseIndexer
    from ..._store_writes import workspace_volume_path
    from ...config._settings import get_config
    from ...indexer._preprocess_cache import preprocess_cache_dir
    from ...indexer._run_ledger_models import index_run_ledger_path
    from ...store_runtime import VaultStore

    model = rag_components["model"]
    sentinel = tmp_path / "EXECUTED.flag"
    extractor = _sentinel_extractor(tmp_path, sentinel)
    _write_approved_config(
        tmp_path,
        "version = 2\n\n"
        '[[rule]]\npattern = "*.pdf"\n'
        f"command = '''{_command(extractor)}'''\n"
        'target = "code"\n'
        'extractor_version = "1"\n'
        'on_error = "skip"\n',
    )
    (tmp_path / ".vaultragignore").write_text(
        f"/{extractor.name}\n",
        encoding="utf-8",
    )
    source = tmp_path / "doc.pdf"
    source.write_bytes(b"\x00\x01 binary")

    env_key = EnvVar.PREPROCESS.value
    previous_env = os.environ.get(env_key)
    os.environ.pop(env_key, None)
    reset_config()
    store = VaultStore(tmp_path)
    indexer = CodebaseIndexer(tmp_path, model, store)
    baseline = indexer.full_index(
        reporter=NullProgressReporter(),
        preflight=indexer.preflight_content(),
    )
    assert baseline.preprocess_ok == 1
    assert sentinel.exists()
    sentinel.unlink()

    data_root = tmp_path / get_config().data_dir
    metadata_path = index_run_ledger_path(workspace_volume_path(tmp_path.resolve()))
    cache_root = preprocess_cache_dir(data_root)
    cache_root.mkdir(parents=True, exist_ok=True)
    (cache_root / "preserved.json").write_bytes(b'{"preserved":true}')
    before_ids = store.get_all_code_ids()
    before_path_ids = store.get_code_ids_by_paths({"doc.pdf"})
    before_metadata = sqlite_contents(metadata_path)
    before_cache = _file_tree_bytes(cache_root)
    assert before_ids
    assert before_path_ids
    return _OffHookSetup(
        indexer,
        store,
        source,
        sentinel,
        env_key,
        previous_env,
        metadata_path,
        cache_root,
        before_ids,
        before_path_ids,
        before_metadata,
        before_cache,
        tmp_path,
    )


def test_real_extractor_receives_canonical_options_and_retains_metadata(
    tmp_path: Path,
) -> None:
    from ...indexer._preprocess_config import load_preprocess_rules
    from ...indexer._preprocess_runner import run_preprocessor

    extractor = tmp_path / "envelope_extractor.py"
    extractor.write_text(
        textwrap.dedent("""
            import json
            import os

            invocation = json.loads(os.environ["VAULTSPEC_PREPROCESS_INVOCATION"])
            source_path = invocation["source_paths"][0]
            print(json.dumps({
                "schema_version": 1,
                "preprocessor_id": "envelope",
                "preprocessor_version": invocation["extractor_version"],
                "source_path": source_path,
                "metadata": {
                    "language": invocation["options"]["language"],
                    "release_date": invocation["options"]["release_date"],
                },
                "units": [{
                    "text": "canonical extractor content",
                    "title": "Handbook",
                    "section": "Introduction",
                    "anchor": source_path + "#page=1",
                    "locator": {"kind": "page", "value": 1},
                    "metadata": {"confidence": 0.98},
                }],
            }))
        """),
        encoding="utf-8",
    )
    _write_config(
        tmp_path,
        "version = 2\n\n"
        '[[rule]]\npattern = "*.bin"\n'
        f"command = '''{_command(extractor)}'''\n"
        'target = "document"\n'
        'extractor_version = "7"\n'
        '[rule.options]\nlanguage = "en"\nrelease_date = 2026-07-22\n',
    )
    source = tmp_path / "manual.bin"
    source.write_bytes(b"real source bytes")
    rule = load_preprocess_rules(tmp_path, strict=True).match(source.name)
    assert rule is not None

    result = run_preprocessor(
        source,
        rule,
        max_emitted_bytes=64 * 1024,
        project_root=tmp_path,
    )

    assert result.status == "ok"
    assert result.output is not None
    assert result.output.metadata == {
        "language": "en",
        "release_date": "2026-07-22",
    }
    assert result.output.preprocessor_version == "7"
    assert result.output.units is not None
    assert result.output.units[0].model_dump(mode="json") == {
        "text": "canonical extractor content",
        "title": "Handbook",
        "section": "Introduction",
        "anchor": "manual.bin#page=1",
        "locator": {"kind": "page", "value": 1, "end": None},
        "metadata": {"confidence": 0.98},
    }


def test_real_extractor_source_redirection_is_rejected(tmp_path: Path) -> None:
    from ...indexer._preprocess_config import load_preprocess_rules
    from ...indexer._preprocess_runner import run_preprocessor

    extractor = tmp_path / "redirecting_extractor.py"
    extractor.write_text(
        "import json\n"
        'print(json.dumps({"schema_version": 1, '
        '"preprocessor_id": "redirect", '
        '"preprocessor_version": "1", '
        '"source_path": "another.bin", "text": "redirected"}))\n',
        encoding="utf-8",
    )
    _write_config(
        tmp_path,
        "version = 2\n\n"
        '[[rule]]\npattern = "*.bin"\n'
        f"command = '''{_command(extractor)}'''\n"
        'target = "document"\n'
        'extractor_version = "1"\n'
        'on_error = "skip"\n',
    )
    source = tmp_path / "manual.bin"
    source.write_bytes(b"real source bytes")
    rule = load_preprocess_rules(tmp_path, strict=True).match(source.name)
    assert rule is not None

    result = run_preprocessor(
        source,
        rule,
        max_emitted_bytes=64 * 1024,
        project_root=tmp_path,
    )

    assert result.status == "skipped"
    assert result.output is None
    assert result.reason is not None
    assert "does not match invoked source" in result.reason


def test_real_extractor_cache_respects_version_path_and_output_cap(
    tmp_path: Path,
) -> None:
    from ...indexer._preprocess_cache import (
        PreprocessCacheIdentity,
        preprocess_cache_dir,
        read_cached_output,
        write_cached_output,
    )
    from ...indexer._preprocess_config import load_preprocess_rules
    from ...indexer._preprocess_runner import run_preprocessor

    extractor = tmp_path / "cache_extractor.py"
    extractor.write_text(
        "import json, os\n"
        "inv = json.loads(os.environ['VAULTSPEC_PREPROCESS_INVOCATION'])\n"
        "print(json.dumps({'schema_version': 1, 'preprocessor_id': 'cache', "
        "'preprocessor_version': inv['extractor_version'], "
        "'source_path': inv['source_paths'][0], 'text': 'cached content'}))\n",
        encoding="utf-8",
    )
    _write_config(
        tmp_path,
        "version = 2\n\n"
        '[[rule]]\npattern = "*.bin"\n'
        f"command = '''{_command(extractor)}'''\n"
        'target = "document"\n'
        'extractor_version = "1"\n',
    )
    first = tmp_path / "first.bin"
    second = tmp_path / "second.bin"
    first.write_bytes(b"identical")
    second.write_bytes(b"identical")
    rule = load_preprocess_rules(tmp_path, strict=True).match(first.name)
    assert rule is not None
    result = run_preprocessor(
        first,
        rule,
        max_emitted_bytes=4096,
        project_root=tmp_path,
    )
    assert result.output is not None
    cache_root = preprocess_cache_dir(tmp_path)
    first_identity = PreprocessCacheIdentity.from_rule(
        source_path=first.name,
        source_hash="same-content-hash",
        rule=rule,
        mode="single",
        max_emitted_bytes=4096,
    )
    write_cached_output(cache_root, first_identity, result.output)

    second_identity = PreprocessCacheIdentity.from_rule(
        source_path=second.name,
        source_hash="same-content-hash",
        rule=rule,
        mode="single",
        max_emitted_bytes=4096,
    )
    version_identity = PreprocessCacheIdentity.from_rule(
        source_path=first.name,
        source_hash="same-content-hash",
        rule=replace(rule, extractor_version="2"),
        mode="single",
        max_emitted_bytes=4096,
    )
    cap_identity = PreprocessCacheIdentity.from_rule(
        source_path=first.name,
        source_hash="same-content-hash",
        rule=rule,
        mode="single",
        max_emitted_bytes=1024,
    )
    assert read_cached_output(cache_root, first_identity) is not None
    assert read_cached_output(cache_root, second_identity) is None
    assert read_cached_output(cache_root, version_identity) is None
    assert read_cached_output(cache_root, cap_identity) is None


@pytest.mark.parametrize(
    ("config_body", "expected_kind"),
    [
        ("version = 1\n", "migration_required"),
        (
            "version = 2\n\n"
            '[[rule]]\npattern = "*.bin"\ncommand = "extract {path}"\n'
            'target = "unsupported"\nextractor_version = "1"\n',
            "admission_config_invalid",
        ),
    ],
)
def test_preprocess_cli_structures_policy_failures_across_commands(
    tmp_path: Path,
    config_body: str,
    expected_kind: str,
) -> None:
    (tmp_path / ".vaultspec").mkdir()
    _write_config(tmp_path, config_body)
    environment = os.environ.copy()
    environment.pop(EnvVar.PREPROCESS.value, None)
    environment[EnvVar.STATUS_DIR.value] = str(tmp_path / "status")

    for command in ("list", "check", "status"):
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "vaultspec_rag",
                "--target",
                str(tmp_path),
                "preprocess",
                command,
                "--json",
            ],
            check=False,
            capture_output=True,
            text=True,
            env=environment,
        )
        assert "Traceback" not in completed.stderr
        payload = json.loads(completed.stdout)
        if command == "status":
            assert completed.returncode == 0
            assert payload["ok"] is True
            assert payload["data"]["config_valid"] is False
            assert payload["data"]["config_error_kind"] == expected_kind
            assert payload["data"]["config_error_message"]
        else:
            assert completed.returncode == 1
            assert payload["ok"] is False
            assert payload["error"] == expected_kind
            assert payload["message"]


@pytest.fixture
def preproc_project(
    rag_components: RagComponentsWithManifest,
    tmp_path: Path,
) -> Generator[_PreprocProject]:
    """A temp project with a command preprocess rule and a binary .pdf source."""
    from ... import CodebaseIndexer
    from ...store_runtime import VaultStore

    model = rag_components["model"]

    script = tmp_path / "pdf_extractor.py"
    script.write_text(textwrap.dedent(_PDF_EXTRACTOR), encoding="utf-8")
    _write_approved_config(
        tmp_path,
        "version = 2\n\n"
        f"[[rule]]\npattern = \"*.pdf\"\ncommand = '''{_command(script)}'''\n"
        'target = "code"\n'
        'extractor_version = "1"\n'
        'on_error = "skip"\n',
    )
    (tmp_path / "report.pdf").write_bytes(b"\x00\x01\x02 binary pdf bytes")

    store = VaultStore(tmp_path)
    code_indexer = CodebaseIndexer(tmp_path, model, store)
    yield _PreprocProject(
        code_indexer=code_indexer,
        store=store,
        model=model,
        reranker=rag_components["reranker"],
        root=tmp_path,
    )
    store.close()


class TestPreprocessEndToEnd:
    @pytest.mark.timeout(600)
    def test_binary_pdf_is_extracted_indexed_and_searchable(
        self, preproc_project: _PreprocProject
    ) -> None:
        from ... import VaultSearcher

        result = preproc_project["code_indexer"].full_index(
            reporter=NullProgressReporter(),
            preflight=preproc_project["code_indexer"].preflight_content(),
        )
        assert result.preprocess_ok == 1
        assert result.preprocess_skipped == 0
        assert preproc_project["store"].count_code() >= 2  # two units

        searcher = VaultSearcher(
            preproc_project["root"],
            preproc_project["model"],
            preproc_project["store"],
            reranker=preproc_project["reranker"],
        )
        results = searcher.search_codebase("quarterly revenue margin", top_k=5)
        assert results
        top = next((r for r in results if _from_fake_pdf(r)), None)
        assert top is not None, "preprocessed unit not found in search results"
        assert top.location.anchor is not None and "#page=" in top.location.anchor
        locator = top.location.native_locator
        assert locator is not None and locator.kind == "page"
        assert preprocessed_of(top).original_path == "report.pdf"

    @pytest.mark.timeout(600)
    def test_hook_runs_directly_through_local_index(
        self, preproc_project: _PreprocProject
    ) -> None:
        # The default-mode path with no containment: an approved, real
        # command hook runs directly through the local index, its unit is
        # indexed and searchable, and the deep-link anchor references the real
        # source - never the ephemeral ``vsrag-hook-`` scratch cwd the child
        # ran in, because the hook reads the original source path directly.
        from ... import VaultSearcher

        result = preproc_project["code_indexer"].full_index(
            reporter=NullProgressReporter(),
            preflight=preproc_project["code_indexer"].preflight_content(),
        )
        assert result.preprocess_ok == 1
        assert result.preprocess_skipped == 0

        searcher = VaultSearcher(
            preproc_project["root"],
            preproc_project["model"],
            preproc_project["store"],
            reranker=preproc_project["reranker"],
        )
        results = searcher.search_codebase(
            "regional sales territory breakdown", top_k=5
        )
        top = next((r for r in results if _from_fake_pdf(r)), None)
        assert top is not None, "hook's unit not indexed"
        assert top.location.anchor is not None
        assert "vsrag-hook-" not in top.location.anchor, (
            "scratch path leaked into the anchor"
        )
        assert "vsrag-hook-" not in preprocessed_of(top).original_path

    @pytest.mark.timeout(600)
    def test_off_kill_switch_skips_hooks(
        self, rag_components: RagComponentsWithManifest, tmp_path: Path
    ) -> None:
        # The kill switch disables execution without erasing ownership. A
        # previously extracted code-owned path therefore remains published as
        # stale when its source changes while execution is off.
        from ...indexer._content_policy import (
            AdmissionReason,
            ContentKind,
        )
        from ...operator_state._features import PreprocessHookState

        setup = _prepare_off_hook_setup(rag_components, tmp_path)
        try:
            os.environ[setup.env_key] = "off"
            reset_config()
            setup.source.write_bytes(b"\x00\x02 changed binary")
            scan = setup.indexer.preflight_content().scan
            sample = next(item for item in scan.samples if item.path == "doc.pdf")
            assert (
                scan.preprocess_mode,
                scan.preprocess_rule_count,
                scan.preprocess_hooks,
                sample.kind,
                sample.admitted,
                sample.reason,
                setup.source in scan.files,
            ) == (
                "off",
                1,
                PreprocessHookState.DISABLED,
                ContentKind.CODE,
                True,
                AdmissionReason.EXPLICIT_ROUTE,
                True,
            )

            result = setup.indexer.incremental_index(
                reporter=NullProgressReporter(),
                changed_paths=[setup.source],
                preflight=setup.indexer.preflight_changed_paths([setup.source]),
            )

            assert (result.added, result.updated, result.removed) == (0, 0, 0)
            assert result.preprocess_ok == 0
            assert result.preprocess_skipped == 1
            assert result.preprocess_failures == [
                "doc.pdf: preprocessing disabled; retained work as stale"
            ]
            assert not setup.sentinel.exists()
            assert setup.store.get_all_code_ids() == setup.before_ids
            assert (
                setup.store.get_code_ids_by_paths({"doc.pdf"}) == setup.before_path_ids
            )
            assert_sqlite_unchanged(setup.metadata_path, setup.before_metadata)
            assert _file_tree_bytes(setup.cache_root) == setup.before_cache
        finally:
            setup.store.close()
            if setup.previous_env is None:
                os.environ.pop(setup.env_key, None)
            else:
                os.environ[setup.env_key] = setup.previous_env
            reset_config()

    @pytest.mark.timeout(600)
    def test_unapproved_root_never_executes_its_hooks(
        self, rag_components: RagComponentsWithManifest, tmp_path: Path
    ) -> None:
        """Indexing a root is not consent to run what its policy file names.

        Mutation check: resolving every root as approved runs the extractor,
        creates the sentinel and fails here on its absence; restoring the
        store lookup passes.
        """
        from ... import CodebaseIndexer
        from ...store_runtime import VaultStore

        sentinel = tmp_path / "EXECUTED.flag"
        extractor = _sentinel_extractor(tmp_path, sentinel)
        _write_config(
            tmp_path,
            "version = 2\n\n"
            '[[rule]]\npattern = "*.pdf"\n'
            f"command = '''{_command(extractor)}'''\n"
            'target = "code"\n'
            'extractor_version = "1"\n'
            'on_error = "skip"\n',
        )
        (tmp_path / ".vaultragignore").write_text(
            f"/{extractor.name}\n", encoding="utf-8"
        )
        (tmp_path / "doc.pdf").write_bytes(b"\x00\x01 binary")
        (tmp_path / "seed.py").write_text(
            "def seed():\n    return 1\n", encoding="utf-8"
        )

        store = VaultStore(tmp_path)
        try:
            indexer = CodebaseIndexer(tmp_path, rag_components["model"], store)
            withheld = indexer.full_index(
                reporter=NullProgressReporter(),
                preflight=indexer.preflight_content(),
            )

            assert not sentinel.exists()
            assert withheld.preprocess_ok == 0
            assert withheld.preprocess_failures == [
                "doc.pdf: preprocessing awaiting approval; not extracted"
            ]
            assert store.get_code_ids_by_paths({"doc.pdf"}) == []
            assert store.get_code_ids_by_paths({"seed.py"})

            approve_preprocess_policy(tmp_path)
            approved = indexer.full_index(
                reporter=NullProgressReporter(),
                preflight=indexer.preflight_content(),
            )

            assert sentinel.exists()
            assert approved.preprocess_ok == 1
            assert store.get_code_ids_by_paths({"doc.pdf"})
        finally:
            store.close()

    @pytest.mark.timeout(600)
    def test_changed_policy_stops_hooks_until_reapproved(
        self, rag_components: RagComponentsWithManifest, tmp_path: Path
    ) -> None:
        # An approval names exact bytes. Editing the policy returns the root
        # to unapproved without erasing ownership: the previously extracted
        # path stays published as stale, exactly as under the kill switch.
        from ...indexer._content_policy import (
            AdmissionReason,
            ContentKind,
        )
        from ...operator_state._features import PreprocessHookState

        setup = _prepare_off_hook_setup(rag_components, tmp_path)
        try:
            config = setup.root / ".vaultragpreprocess.toml"
            config.write_text(
                config.read_text(encoding="utf-8") + "# edited after approval\n",
                encoding="utf-8",
            )
            setup.source.write_bytes(b"\x00\x02 changed binary")
            scan = setup.indexer.preflight_content().scan
            sample = next(item for item in scan.samples if item.path == "doc.pdf")
            assert (
                scan.preprocess_mode,
                scan.preprocess_rule_count,
                scan.preprocess_hooks,
                sample.kind,
                sample.admitted,
                sample.reason,
                setup.source in scan.files,
            ) == (
                "default",
                1,
                PreprocessHookState.UNAPPROVED,
                ContentKind.CODE,
                True,
                AdmissionReason.EXPLICIT_ROUTE,
                True,
            )

            result = setup.indexer.incremental_index(
                reporter=NullProgressReporter(),
                changed_paths=[setup.source],
                preflight=setup.indexer.preflight_changed_paths([setup.source]),
            )

            assert (result.added, result.updated, result.removed) == (0, 0, 0)
            assert result.preprocess_ok == 0
            assert result.preprocess_skipped == 1
            assert result.preprocess_failures == [
                "doc.pdf: preprocessing awaiting approval; not extracted"
            ]
            assert not setup.sentinel.exists()
            assert setup.store.get_all_code_ids() == setup.before_ids
            assert (
                setup.store.get_code_ids_by_paths({"doc.pdf"}) == setup.before_path_ids
            )
            assert_sqlite_unchanged(setup.metadata_path, setup.before_metadata)
            assert _file_tree_bytes(setup.cache_root) == setup.before_cache

            approve_preprocess_policy(setup.root)
            resumed = setup.indexer.incremental_index(
                reporter=NullProgressReporter(),
                changed_paths=[setup.source],
                preflight=setup.indexer.preflight_changed_paths([setup.source]),
            )
            assert setup.sentinel.exists()
            assert resumed.preprocess_ok == 1
        finally:
            setup.store.close()
            if setup.previous_env is None:
                os.environ.pop(setup.env_key, None)
            else:
                os.environ[setup.env_key] = setup.previous_env
            reset_config()

    @pytest.mark.timeout(600)
    def test_incremental_routes_changed_binary_through_preprocessor(
        self, preproc_project: _PreprocProject
    ) -> None:
        indexer = preproc_project["code_indexer"]
        store = preproc_project["store"]
        indexer.full_index(
            reporter=NullProgressReporter(),
            preflight=indexer.preflight_content(),
        )
        before = store.count_code()

        new_pdf = preproc_project["root"] / "appendix.pdf"
        new_pdf.write_bytes(b"\x00\x01 another binary")
        # The scoped path is exactly what the watcher invokes on a change.
        result = indexer.incremental_index(
            reporter=NullProgressReporter(),
            changed_paths=[new_pdf],
            preflight=indexer.preflight_changed_paths([new_pdf]),
        )
        assert result.preprocess_ok == 1
        assert result.added > 0
        assert store.count_code() > before

    @pytest.mark.timeout(600)
    def test_skipped_preprocessor_converges_unchanged_source_hash(
        self, rag_components: RagComponentsWithManifest, tmp_path: Path
    ) -> None:
        from ... import CodebaseIndexer
        from ...config._settings import get_config
        from ...indexer._content_policy import ContentKind
        from ...indexer._file_state import FileStateKind
        from ...indexer._run_ledger_models import (
            RunTerminalState,
            index_run_ledger_path,
        )
        from ...indexer._run_ledger_runtime import RunLedger
        from ...store_runtime import VaultStore

        model = rag_components["model"]
        script = tmp_path / "boom.py"
        script.write_text(_FAILING_EXTRACTOR, encoding="utf-8")
        _write_approved_config(
            tmp_path,
            "version = 2\n\n"
            f"[[rule]]\npattern = \"*.pdf\"\ncommand = '''{_command(script)}'''\n"
            'target = "code"\n'
            'extractor_version = "1"\n'
            'on_error = "skip"\n',
        )
        (tmp_path / "broken.pdf").write_bytes(b"\x00\x01 binary")

        store = VaultStore(tmp_path)
        try:
            indexer = CodebaseIndexer(tmp_path, model, store)
            for _attempt in range(2):
                result = indexer.full_index(
                    reporter=NullProgressReporter(),
                    preflight=indexer.preflight_content(),
                )
                assert result.preprocess_skipped == 1
                assert "broken.pdf" not in published_content_identities(
                    tmp_path, PublicSourceType.CODE
                )
                assert store.get_code_ids_by_paths({"broken.pdf"}) == []

                ledger = RunLedger(
                    index_run_ledger_path(tmp_path / get_config().data_dir)
                )
                generation = latest_generation(ledger, ContentKind.CODE)
                assert generation is not None
                assert generation.terminal_state is RunTerminalState.SUCCEEDED
                state = next(
                    item
                    for item in ledger.iter_file_states(generation.generation_id)
                    if item.rel_path == "broken.pdf"
                )
                assert state.state is FileStateKind.POLICY_REJECTED
                assert state.converged
        finally:
            store.close()

    @pytest.mark.timeout(600)
    def test_ignore_edit_requires_explicit_rebuild_before_pruning(
        self, rag_components: RagComponentsWithManifest, tmp_path: Path
    ) -> None:
        # An ignore edit changes global membership. The watcher carries only
        # bounded scope, so it must refuse to manufacture unscoped authority;
        # an explicit rebuild then prunes the newly ignored file.
        from ... import CodebaseIndexer
        from ..._job_errors import JobError, JobErrorKind
        from ...store_runtime import VaultStore

        model = rag_components["model"]
        (tmp_path / "keep.py").write_text(
            "def keep_me():\n    return 'retained module'\n", encoding="utf-8"
        )
        (tmp_path / "drop.py").write_text(
            "def drop_me():\n    return 'stale module'\n", encoding="utf-8"
        )

        store = VaultStore(tmp_path)
        try:
            indexer = CodebaseIndexer(tmp_path, model, store)
            indexer.full_index(
                reporter=NullProgressReporter(),
                preflight=indexer.preflight_content(),
            )
            assert store.get_code_ids_by_paths({"drop.py"}), (
                "precondition: drop.py must be indexed before the ignore edit"
            )

            ignore = tmp_path / ".vaultragignore"
            ignore.write_text("drop.py\n", encoding="utf-8")
            with pytest.raises(JobError) as raised:
                indexer.incremental_index(
                    reporter=NullProgressReporter(),
                    changed_paths=[ignore],
                    preflight=indexer.preflight_changed_paths([ignore]),
                )
            assert raised.value.error_kind is JobErrorKind.FULL_REINDEX_REQUIRED
            indexer.full_index(
                reporter=NullProgressReporter(),
                preflight=indexer.preflight_content(),
            )
            assert not store.get_code_ids_by_paths({"drop.py"}), (
                "newly-ignored file's chunks were not pruned"
            )
            assert store.get_code_ids_by_paths({"keep.py"}), (
                "unrelated file's chunks were dropped by the reconcile"
            )
        finally:
            store.close()

    @pytest.mark.timeout(600)
    def test_passthrough_indexes_raw_text(
        self, rag_components: RagComponentsWithManifest, tmp_path: Path
    ) -> None:
        # TST-002: a preprocess-matched file whose extractor fails under
        # on_error=passthrough is chunked as raw text and stays searchable.
        from ... import CodebaseIndexer, VaultSearcher
        from ...store_runtime import VaultStore

        model = rag_components["model"]
        script = tmp_path / "boom.py"
        script.write_text(_FAILING_EXTRACTOR, encoding="utf-8")
        _write_approved_config(
            tmp_path,
            "version = 2\n\n"
            f"[[rule]]\npattern = \"*.log\"\ncommand = '''{_command(script)}'''\n"
            'target = "code"\n'
            'extractor_version = "1"\n'
            'on_error = "passthrough"\n',
        )
        # .log is not a supported extension; the rule match admits it, and
        # passthrough then chunks the raw text.
        (tmp_path / "notes.log").write_text(
            "passthrough sentinel phrase about quarterly logistics", encoding="utf-8"
        )

        store = VaultStore(tmp_path)
        try:
            indexer = CodebaseIndexer(tmp_path, model, store)
            indexer.full_index(
                reporter=NullProgressReporter(),
                preflight=indexer.preflight_content(),
            )
            searcher = VaultSearcher(
                tmp_path, model, store, reranker=rag_components["reranker"]
            )
            results = searcher.search_codebase(
                "passthrough sentinel logistics", top_k=5
            )
            hit = next((r for r in results if "notes.log" in r.location.path), None)
            assert hit is not None, "passthrough raw text not indexed"
            assert hit.preprocessed_source is None  # raw chunk, not a preproc unit
        finally:
            store.close()

    @pytest.mark.timeout(600)
    def test_command_change_reextracts(
        self, rag_components: RagComponentsWithManifest, tmp_path: Path
    ) -> None:
        # TST-003: bumping a rule's command (the cache lever) re-extracts the
        # same unchanged source rather than serving stale cached output.
        from ... import CodebaseIndexer, VaultSearcher
        from ...store_runtime import VaultStore

        model = rag_components["model"]

        def _emit(token: str) -> Path:
            s = tmp_path / f"extract_{token}.py"
            s.write_text(
                "import json, sys\n"
                "print(json.dumps({'schema_version': 1, 'preprocessor_id': 'v',\n"
                f"  'preprocessor_version': '{token}', 'source_path': sys.argv[1],\n"
                f"  'units': [{{'text': 'unique token {token} content'}}]}}))\n",
                encoding="utf-8",
            )
            return s

        source = tmp_path / "doc.pdf"
        source.write_bytes(b"\x00\x01binary")

        def _config(command: str) -> str:
            return (
                "version = 2\n\n"
                f"[[rule]]\npattern = \"*.pdf\"\ncommand = '''{command}'''\n"
                'target = "code"\n'
                'extractor_version = "1"\n'
            )

        store = VaultStore(tmp_path)
        try:
            _write_approved_config(tmp_path, _config(_command(_emit("alpha"))))
            indexer = CodebaseIndexer(tmp_path, model, store)
            indexer.full_index(
                reporter=NullProgressReporter(),
                preflight=indexer.preflight_content(),
            )
            searcher = VaultSearcher(
                tmp_path, model, store, reranker=rag_components["reranker"]
            )
            assert any(
                "alpha" in r.text.preview_excerpt
                for r in searcher.search_codebase("unique token alpha", top_k=5)
            )

            # Bump the command -> new cache key -> re-extract on clean rebuild.
            # The new command is a new policy, so the operator approves again.
            _write_approved_config(tmp_path, _config(_command(_emit("beta"))))
            indexer.full_index(
                clean=True,
                reporter=NullProgressReporter(),
                preflight=indexer.preflight_content(),
            )
            beta = searcher.search_codebase("unique token beta", top_k=5)
            assert any("beta" in r.text.preview_excerpt for r in beta)
        finally:
            store.close()

    @pytest.mark.timeout(600)
    def test_incremental_skip_converges_as_policy_rejection(
        self, rag_components: RagComponentsWithManifest, tmp_path: Path
    ) -> None:
        # The scoped path applies the same skip policy as a full publication:
        # the rejected source is durable, absent from storage, and converged.
        from ... import CodebaseIndexer
        from ...config._settings import get_config
        from ...indexer._content_policy import ContentKind
        from ...indexer._file_state import FileStateKind
        from ...indexer._run_ledger_models import index_run_ledger_path
        from ...indexer._run_ledger_runtime import RunLedger
        from ...store_runtime import VaultStore

        model = rag_components["model"]
        script = tmp_path / "boom.py"
        script.write_text(_FAILING_EXTRACTOR, encoding="utf-8")
        _write_approved_config(
            tmp_path,
            "version = 2\n\n"
            f"[[rule]]\npattern = \"*.pdf\"\ncommand = '''{_command(script)}'''\n"
            'target = "code"\n'
            'extractor_version = "1"\n'
            'on_error = "skip"\n',
        )
        broken = tmp_path / "broken.pdf"
        seed = tmp_path / "seed.py"
        seed.write_text("def seed():\n    return 1\n", encoding="utf-8")

        store = VaultStore(tmp_path)
        try:
            indexer = CodebaseIndexer(tmp_path, model, store)
            indexer.full_index(
                reporter=NullProgressReporter(),
                preflight=indexer.preflight_content(),
            )
            broken.write_bytes(b"\x00\x01 binary")
            result = indexer.incremental_index(
                reporter=NullProgressReporter(),
                changed_paths=[broken],
                preflight=indexer.preflight_changed_paths([broken]),
            )
            assert result.preprocess_skipped == 1
            assert any("broken.pdf" in failure for failure in indexer._prep_skips)
            assert store.get_code_ids_by_paths({"broken.pdf"}) == []
            ledger = RunLedger(index_run_ledger_path(tmp_path / get_config().data_dir))
            generation = latest_generation(ledger, ContentKind.CODE)
            assert generation is not None
            state = next(
                item
                for item in ledger.iter_file_states(generation.generation_id)
                if item.rel_path == "broken.pdf"
            )
            assert state.state is FileStateKind.POLICY_REJECTED
            assert state.converged
        finally:
            store.close()
