"""One real-GPU experiment producing every frozen-corpus ranking gate's evidence.

The intent-ranking metrics and the persona testimonials are two views of the
same experiment: both score pre-declared authorities against a real GPU index
of the frozen reference vault (see :mod:`..quality._frozen_corpus`). Building
that index is by far the most expensive setup in the suite - it materialises
and embeds the whole pinned vault - and running it once per gate indexed the
identical corpus twice for no additional coverage.

The pinned corpus never changes, so its index is kept between sessions and
reused once proved current: the production incremental run confirms the
publication, and the stored payloads and a re-encoded sample are compared with
what the current code produces. Only a refused or mismatched index is rebuilt.

So the corpus is materialised and indexed exactly once here, both gates' real
searches run against it, and the observations are handed back as one typed
record. The work runs on the session-shared embedding model and reranker: a
private copy of either is a second full model set on a card the suite already
fills, and oversubscribing the device spills into shared system memory and
slows every later forward pass. Hugging Face acquisition stays bounded where
it belongs - in the killable snapshot worker those two session fixtures call
before constructing anything cache-only - so no metadata retry can reach this
module. It runs the experiment; the test modules decide what the results mean.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import time
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast

from .._result_factories import record_of
from ..quality._frozen_corpus import (
    FROZEN_VAULT_REF,
    frozen_vault_document_count,
    materialize_frozen_vault,
)
from ..quality.metrics import (
    authoritative_at_k,
    mrr_at_first_grade,
    ndcg_at_k,
    role_precision_at_k,
)
from ..quality.rubric import Intent

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from sentence_transformers import CrossEncoder

    from ..._store_models import VaultChunk
    from ...embeddings import EmbeddingModel
    from ...search import SearchResult, VaultSearcher
    from ...store_runtime import VaultStore

logger = logging.getLogger(__name__)

#: Overrides where the frozen corpus and its index persist between sessions.
CORPUS_CACHE_ENV = "VAULTSPEC_RAG_TEST_CORPUS_CACHE"

#: How long a session waits for another one to finish with the cached index.
_CACHE_LOCK_TIMEOUT_SECONDS = 900.0
_CACHE_LOCK_POLL_SECONDS = 0.5

#: Loopback range the cached index's server is preferred in. Every proof the
#: run ledger publishes names the server's endpoint, so the index is reusable
#: only by a session that serves it on the same one. Even, and below every
#: platform's ephemeral range, so the preferred pair is not handed out to
#: some other test's server.
_SERVER_PORT_FLOOR = 24000
_SERVER_PORT_PAIRS = 1000

#: Re-encoded sample: the longest embedding inputs, plus evenly spaced others.
_SAMPLE_LONGEST = 4
_SAMPLE_SPREAD = 4

#: A stored vector counts as current when re-encoding it reproduces it to
#: within half-precision batch noise; a different model, prompt or truncation
#: lands far below.
_DENSE_MATCH_FLOOR = 0.999
_SPARSE_MATCH_FLOOR = 0.99

#: Depth the intent gate scores to, and the ``top_k`` its searches request.
NDCG_K = 10

#: The gold grade that marks a document as the authority for its query.
AUTHORITATIVE_GRADE = 3

#: Depth a persona actually reads, and the ``top_k`` testimonial searches request.
TESTIMONIAL_TOP_K = 5

#: The ``top_k`` evidence searches request; the depth an agent's page holds.
EVIDENCE_TOP_K = 10

_QUALITY_DIR = Path(__file__).resolve().parents[1] / "quality"
_QUERYSET = _QUALITY_DIR / "intent_queries.toml"
_EVIDENCE_CASES = _QUALITY_DIR / "evidence_queries.toml"

# A single labeled query: ``text``, ``intent``, and a list of ``{doc_id, grade}``.
type Query = dict[str, object]


@dataclass
class Scenario:
    """A persona's pre-declared search expectation."""

    persona: str
    intent: str
    query: str
    expected_authority: str  # doc_id that should lead for this persona


# Personas map one-to-one to intents. Each expected_authority is the document
# the persona expects to lead, declared before any search runs.
SCENARIOS: list[Scenario] = [
    Scenario(
        persona="orienting newcomer",
        intent="orientation",
        query="decision on gpu lock scope",
        expected_authority="adr/2026-06-12-service-concurrency-adr",
    ),
    Scenario(
        persona="orienting newcomer",
        intent="orientation",
        query="qdrant server mode with provisioned binary verification",
        expected_authority="adr/2026-06-12-qdrant-server-provisioning-adr",
    ),
    Scenario(
        persona="debugging maintainer",
        intent="debugging",
        query="narrow the gpu lock to model forward calls in the search path",
        expected_authority=(
            "exec/2026-06-12-service-concurrency/"
            "2026-06-12-service-concurrency-W03-P06-S15"
        ),
    ),
]


class QueryEvidence(TypedDict):
    """One real search result set together with its computed quality report."""

    report: dict[str, object]
    ranked_ids: list[str]
    doc_types: list[str]


class TestimonialEvidence(TypedDict):
    """One persona scenario's real observed ranking, before any verdict."""

    persona: str
    intent: str
    query: str
    expected_authority: str
    observed_top: list[str]


class EvidenceGold(TypedDict):
    """One labelled answer: the record, its nearest heading, the verbatim span."""

    doc_id: str
    section: str
    evidence: str


class EvidenceCase(TypedDict):
    """One evidence-labelled query, authored from the documents alone."""

    id: str
    query: str
    gold: list[EvidenceGold]


class EvidenceHit(TypedDict):
    """One returned vault hit as a caller sees it.

    ``span_text`` is the materialised file's own text at the reported line
    span, read independently of the searcher, or ``None`` when the hit
    reports no span.
    """

    doc_id: str
    snippet: str
    section: str | None
    line_start: int | None
    line_end: int | None
    span_text: str | None


class EvidenceObservation(TypedDict):
    """One evidence case's real result page."""

    case_id: str
    hits: list[EvidenceHit]


class FrozenCorpusEvidence(TypedDict):
    """Serializable evidence produced by the bounded real-GPU worker."""

    corpus_documents: int
    indexed_documents: int
    queries: list[QueryEvidence]
    testimonials: list[TestimonialEvidence]
    evidence: list[EvidenceObservation]


def repo_root() -> Path:
    """Return the worktree root containing the project ``.vault/``."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / ".vault").is_dir():
            return parent
    msg = "could not locate project .vault/ above the test module"
    raise RuntimeError(msg)


def load_queries() -> list[Query]:
    """Load the labeled query set; each entry has text, intent, and gold."""
    data = tomllib.loads(_QUERYSET.read_text(encoding="utf-8"))
    return cast("list[Query]", data.get("query", []))


def load_evidence_cases() -> list[EvidenceCase]:
    """Load the evidence-labelled cases; each names its gold records and spans."""
    data = tomllib.loads(_EVIDENCE_CASES.read_text(encoding="utf-8"))
    return [
        EvidenceCase(
            id=str(case["id"]),
            query=str(case["query"]),
            gold=[
                EvidenceGold(
                    doc_id=str(gold["doc_id"]),
                    section=str(gold["section"]),
                    evidence=str(gold["evidence"]),
                )
                for gold in case["gold"]
            ],
        )
        for case in data.get("case", [])
    ]


def gold_map(query: Query) -> dict[str, int]:
    """Build a ``{doc_id: grade}`` mapping from a query's gold judgments."""
    judgments = cast("list[dict[str, object]]", query.get("gold", []))
    return {str(j["doc_id"]): int(cast("int", j["grade"])) for j in judgments}


def evaluate_query(ranked_ids: list[str], query: Query) -> dict[str, object]:
    """Score one query's ranked result ids against its gold grades.

    Returns a per-query report carrying the intent, NDCG@k, the
    intent-appropriate headline (Authoritative@3 for orientation, MRR for
    debugging/implementation), and role-precision@3.
    """
    gold = gold_map(query)
    intent = Intent(str(query["intent"]))
    report: dict[str, object] = {
        "text": query["text"],
        "intent": str(intent),
        "ndcg_at_k": round(ndcg_at_k(ranked_ids, gold, NDCG_K), 4),
        "role_precision_at_3": round(role_precision_at_k(ranked_ids, gold, 3), 4),
    }
    if intent is Intent.ORIENTATION:
        report["authoritative_at_3"] = authoritative_at_k(
            ranked_ids, gold, 3, min_grade=AUTHORITATIVE_GRADE
        )
    else:
        # Debugging/implementation: how high the top gold artifact (the grade-3
        # exec record or plan) lands.
        report["mrr_at_grade_3"] = round(
            mrr_at_first_grade(ranked_ids, gold, min_grade=AUTHORITATIVE_GRADE), 4
        )
    return report


def real_vault_document_count(vault_root: Path | None = None) -> int:
    """Count the Markdown documents in the frozen reference corpus.

    With no explicit root, count the frozen ref's tree directly so the
    harness corpus-count invariant matches the materialised frozen corpus,
    not the live vault that keeps growing under it.
    """
    if vault_root is None:
        return frozen_vault_document_count(repo_root=repo_root())
    return sum(
        1
        for path in vault_root.rglob("*.md")
        if "data" not in path.relative_to(vault_root).parts
    )


def _copy_real_vault_corpus(destination_root: Path) -> int:
    """Materialise the frozen reference vault so the gold cannot drift.

    See :mod:`..quality._frozen_corpus`: the gold is scored against the vault
    at its calibration commit, not the live, still-growing tree.
    """
    destination_vault = materialize_frozen_vault(
        destination_root, repo_root=repo_root()
    )
    (destination_root / ".vaultspec").mkdir(parents=True, exist_ok=True)

    labelled = [doc_id for query in load_queries() for doc_id in gold_map(query)]
    labelled += [
        gold["doc_id"] for case in load_evidence_cases() for gold in case["gold"]
    ]
    for doc_id in labelled:
        if not (destination_vault / f"{doc_id}.md").is_file():
            msg = f"labeled document absent from the frozen corpus: {doc_id}"
            raise RuntimeError(msg)
    return real_vault_document_count(destination_vault)


def _span_text(root: Path, result: SearchResult) -> str | None:
    """Read the file's own lines at a hit's reported span, or ``None``."""
    if result.location.line_start is None or result.location.line_end is None:
        return None
    lines = (root / result.location.path).read_text(encoding="utf-8").splitlines()
    return "\n".join(lines[result.location.line_start - 1 : result.location.line_end])


def _observe_evidence(root: Path, searcher: VaultSearcher) -> list[EvidenceObservation]:
    """Run every evidence case and record each hit as a caller receives it."""
    observations: list[EvidenceObservation] = []
    for case in load_evidence_cases():
        results = searcher.search_vault(case["query"], top_k=EVIDENCE_TOP_K)
        observations.append(
            EvidenceObservation(
                case_id=case["id"],
                hits=[
                    EvidenceHit(
                        doc_id=result.id,
                        snippet=result.text.preview_excerpt,
                        section=result.location.section,
                        line_start=result.location.line_start,
                        line_end=result.location.line_end,
                        span_text=_span_text(root, result),
                    )
                    for result in results
                ],
            )
        )
    return observations


def frozen_corpus_cache_root() -> Path:
    """Return where the frozen corpus and its index persist between sessions.

    Outside the checkout on purpose: CI checkouts are cleaned between runs,
    and the index is only worth keeping if the next session finds it.
    """
    configured = os.environ.get(CORPUS_CACHE_ENV)
    base = (
        Path(configured)
        if configured
        else Path.home() / ".cache" / "vaultspec-rag-tests"
    )
    return base / "frozen-corpus" / FROZEN_VAULT_REF[:12]


@contextmanager
def _exclusive_cache(root: Path) -> Generator[None]:
    """Hold the cross-process lock that serialises every user of *root*.

    The embedded store is single-process, and two sessions refreshing the
    same tree would rewrite files under each other's index run.
    """
    from ..._fd_lock import lock_fd_exclusive, unlock_fd

    root.parent.mkdir(parents=True, exist_ok=True)
    lock_path = root.parent / f"{root.name}.lock"
    deadline = time.monotonic() + _CACHE_LOCK_TIMEOUT_SECONDS
    with lock_path.open("a+b") as handle:
        while True:
            try:
                lock_fd_exclusive(handle.fileno())
                break
            except OSError:
                if time.monotonic() >= deadline:
                    msg = (
                        f"frozen-corpus cache {root} stayed locked for "
                        f"{_CACHE_LOCK_TIMEOUT_SECONDS:.0f}s by another session"
                    )
                    raise TimeoutError(msg) from None
                time.sleep(_CACHE_LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            unlock_fd(handle.fileno())


def frozen_corpus_server_ports(root: Path) -> tuple[int, int]:
    """Return the HTTP and gRPC ports *root*'s index is served on.

    Derived from the cache path, so every session serving the same cache
    names the same endpoint and the persisted proof stays compatible. When
    either port is taken, fresh ephemeral ports are returned instead: the
    endpoint then differs from the one the proof records, the production
    incremental run refuses the index, and it is rebuilt rather than reused.
    """
    from .._ports import bind_released_loopback_port, free_loopback_port

    digest = hashlib.blake2b(str(root.resolve()).encode(), digest_size=4).digest()
    http_port = _SERVER_PORT_FLOOR + 2 * (
        int.from_bytes(digest, "big") % _SERVER_PORT_PAIRS
    )
    grpc_port = http_port + 1
    try:
        bind_released_loopback_port(http_port)
        bind_released_loopback_port(grpc_port)
    except OSError:
        logger.warning(
            "frozen-corpus server ports %d/%d are taken; serving on fresh ports "
            "forces a rebuild",
            http_port,
            grpc_port,
        )
        return free_loopback_port(), free_loopback_port()
    return http_port, grpc_port


@contextmanager
def _serve_frozen_index(root: Path) -> Generator[None]:
    """Serve *root*'s index from a real Qdrant server for the block.

    The production default backend, and the one whose sparse search is an
    inverted index rather than a brute-force scan of every stored point. Its
    storage sits beside *root*, not in it, so a rebuild can discard the tree
    while the server runs.
    """
    from ...config._types import EnvVar
    from ..conftest import managed_env
    from ._helpers import provisioned_qdrant_binary, serve_qdrant

    http_port, grpc_port = frozen_corpus_server_ports(root)
    with (
        contextmanager(serve_qdrant)(
            provisioned_qdrant_binary(),
            root.parent / f"{root.name}.qdrant",
            http_port=http_port,
            grpc_port=grpc_port,
        ) as server,
        managed_env(**{EnvVar.QDRANT_URL.value: server.url}),
    ):
        yield


def _refresh_frozen_tree(root: Path) -> int:
    """Rewrite *root*'s ``.vault`` to exactly the frozen ref, keeping its index.

    Every document is re-extracted and anything the ref does not hold is
    removed, so a persisted tree cannot drift from the pinned corpus. Only the
    index's own data directory survives; the index run then decides, from
    content hashes, that nothing changed.
    """
    from ..._store_writes import workspace_volume_path

    data_dir = workspace_volume_path(root)
    vault = root / ".vault"
    if vault.is_dir():
        for child in vault.iterdir():
            if child == data_dir or child in data_dir.parents:
                continue
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
    return _copy_real_vault_corpus(root)


def _expected_chunks(root: Path) -> list[VaultChunk]:
    """Chunk the frozen tree the way the current indexer would, CPU only."""
    from ...config._settings import get_config
    from ...indexer._vault_prep import (
        iter_vault_document_paths,
        prepare_document,
        split_documents,
    )

    docs = [
        doc
        for path in iter_vault_document_paths(root)
        if (doc := prepare_document(path, root, skip_read_errors=False)) is not None
    ]
    return split_documents(docs, int(get_config().vault_chunk_chars))


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norm = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    return dot / norm if norm else 0.0


def _sparse_cosine(
    left: tuple[Sequence[int], Sequence[float]],
    right: tuple[Sequence[int], Sequence[float]],
) -> float:
    left_map = dict(zip(left[0], left[1], strict=True))
    right_map = dict(zip(right[0], right[1], strict=True))
    dot = sum(value * right_map.get(index, 0.0) for index, value in left_map.items())
    norm = math.sqrt(sum(v * v for v in left_map.values())) * math.sqrt(
        sum(v * v for v in right_map.values())
    )
    return dot / norm if norm else 0.0


def _vector_sample(chunks: list[VaultChunk]) -> list[VaultChunk]:
    """Pick the chunks whose stored vectors are re-encoded and compared.

    The longest embedding inputs are where a truncation or sequence-length
    change shows first; the evenly spaced rest cover ordinary chunks.
    """
    from ...indexer._slicing import vault_embed_text

    by_length = sorted(chunks, key=lambda chunk: -len(vault_embed_text(chunk)))
    picked = {chunk.point_key: chunk for chunk in by_length[:_SAMPLE_LONGEST]}
    by_key = sorted(chunks, key=lambda chunk: chunk.point_key)
    step = max(1, len(by_key) // _SAMPLE_SPREAD)
    for chunk in by_key[::step][:_SAMPLE_SPREAD]:
        picked.setdefault(chunk.point_key, chunk)
    return list(picked.values())


def stored_index_mismatch(
    root: Path,
    store: VaultStore,
    model: EmbeddingModel,
) -> str | None:
    """Return why the stored index is not what the current code would build.

    ``None`` means every stored point carries exactly the payload the current
    chunker produces for the pinned corpus - no point missing, none extra -
    and a re-encoded sample matches its stored vectors. The publication proof
    an incremental run checks covers content hashes and the configured models
    with the commits their weights load at, not the chunker's code or the
    vectors the runtime computes from those weights, so those are checked here
    against the real output instead.
    """
    from ..._store_models import _vault_chunk_payload
    from ...config._settings import get_config
    from ...indexer._slicing import vault_embed_text
    from ...indexer._streaming import _populate_vector_fields, _transfer_to_cpu

    chunks = _expected_chunks(root)
    stored_count = store.count()
    if stored_count != len(chunks):
        return (
            f"store holds {stored_count} points, current chunker yields {len(chunks)}"
        )
    stored = store.retrieve_donor_points(
        store.TABLE_NAME, [chunk.point_key for chunk in chunks]
    )
    for chunk in chunks:
        point = stored.get(chunk.point_key)
        if point is None:
            return f"point {chunk.point_key} is missing"
        expected = json.loads(json.dumps(_vault_chunk_payload(chunk)))
        if point.payload != expected:
            changed = sorted(
                key
                for key in set(point.payload) | set(expected)
                if point.payload.get(key) != expected.get(key)
            )
            return f"point {chunk.point_key} payload differs in {changed}"

    sample = _vector_sample(chunks)
    texts = [vault_embed_text(chunk) for chunk in sample]
    sparse_enabled = bool(get_config().sparse_enabled)
    dense = _transfer_to_cpu(model.encode_documents_on_device(texts))
    sparse = (
        model.encode_documents_sparse(texts) if sparse_enabled else [None] * len(texts)
    )
    _populate_vector_fields(sample, dense, sparse)
    for chunk in sample:
        point = stored[chunk.point_key]
        dense_similarity = _cosine(chunk.vector, point.dense)
        if dense_similarity < _DENSE_MATCH_FLOOR:
            return (
                f"dense vector of {chunk.point_key} re-encodes at cosine "
                f"{dense_similarity:.5f}"
            )
        if not sparse_enabled:
            continue
        sparse_similarity = _sparse_cosine(
            (chunk.sparse_indices, chunk.sparse_values),
            (point.sparse_indices or [], point.sparse_values or []),
        )
        if sparse_similarity < _SPARSE_MATCH_FLOOR:
            return (
                f"sparse vector of {chunk.point_key} re-encodes at cosine "
                f"{sparse_similarity:.5f}"
            )
    return None


def _open_confirmed_index(
    root: Path,
    model: EmbeddingModel,
) -> tuple[VaultStore, int, bool]:
    """Open *root*'s index, reusing it only once proved current.

    The pinned corpus never changes, so a previous session's index is work
    already done. The production incremental run confirms the publication and
    content hashes, and :func:`stored_index_mismatch` confirms what that proof
    does not cover. Anything less than both - no index yet, a refused or
    failed run, a mismatch - discards the tree and rebuilds it through the
    production full index, whose output must then pass the same check.

    Returns the open store, the indexed document count, and whether the
    persisted index was reused.
    """
    from ... import VaultIndexer
    from ..._job_admission import admits_first_build
    from ..._job_errors import JobError
    from ..._publication_state import IndexTransitionError
    from ..._source_types import PublicSourceType
    from ...indexer._publication_proof import ProofUnverifiableError
    from ...indexer._run_ledger_models import RunLedgerError
    from ...progress import NullProgressReporter
    from ...store_runtime import VaultStore

    if not admits_first_build(root, PublicSourceType.VAULT, initiator_kind="api"):
        store = VaultStore(root)
        try:
            reused = VaultIndexer(root, model, store).incremental_index(
                reporter=NullProgressReporter()
            )
        except (
            JobError,
            RunLedgerError,
            IndexTransitionError,
            ProofUnverifiableError,
        ) as exc:
            # The production refusals of an index that cannot parent an
            # incremental run; the remedy they name is the rebuild below.
            mismatch = f"incremental run refused: {exc}"
        else:
            mismatch = stored_index_mismatch(root, store, model)
            if mismatch is None:
                return store, reused.total, True
        store.close()
        logger.warning("rebuilding the frozen-corpus index at %s: %s", root, mismatch)

    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    _copy_real_vault_corpus(root)
    store = VaultStore(root)
    result = VaultIndexer(root, model, store).full_index(
        reporter=NullProgressReporter()
    )
    mismatch = stored_index_mismatch(root, store, model)
    if mismatch is not None:
        store.close()
        msg = f"a fresh production build fails its own reuse check: {mismatch}"
        raise AssertionError(msg)
    return store, result.total, False


def build_frozen_corpus_evidence(
    root: Path,
    model: EmbeddingModel,
    reranker: CrossEncoder,
) -> FrozenCorpusEvidence:
    """Index the frozen corpus under *root* and record every gate's observations.

    *root* persists between sessions (see :func:`frozen_corpus_cache_root`),
    and a still-current index there is reused rather than re-encoded. The
    index is served from a real Qdrant server on ports stable for *root* (see
    :func:`frozen_corpus_server_ports`).

    Takes the session's own model and reranker rather than constructing either:
    the reranker arrives the way the service injects it, so no searcher here
    lazily loads a private copy, and nothing in this module can reach Hugging
    Face.
    """
    with _exclusive_cache(root), _serve_frozen_index(root):
        return _observe_frozen_corpus(root, model, reranker)


def _observe_frozen_corpus(
    root: Path,
    model: EmbeddingModel,
    reranker: CrossEncoder,
) -> FrozenCorpusEvidence:
    from ... import VaultSearcher

    root.mkdir(parents=True, exist_ok=True)
    corpus_documents = _refresh_frozen_tree(root)
    store, indexed_documents, reused = _open_confirmed_index(root, model)
    logger.info("frozen-corpus index %s at %s", "reused" if reused else "built", root)
    searcher = VaultSearcher(root, model, store, reranker=reranker)
    try:
        query_evidence: list[QueryEvidence] = []
        for query in load_queries():
            results: list[SearchResult] = searcher.search_vault(
                str(query["text"]),
                top_k=NDCG_K,
                intent=str(query["intent"]),
            )
            ranked_ids = [result.id for result in results]
            query_evidence.append(
                QueryEvidence(
                    report=evaluate_query(ranked_ids, query),
                    ranked_ids=ranked_ids,
                    doc_types=[record_of(result).doc_type or "" for result in results],
                ),
            )

        testimonial_evidence: list[TestimonialEvidence] = []
        for scenario in SCENARIOS:
            scenario_results = searcher.search_vault(
                scenario.query,
                top_k=TESTIMONIAL_TOP_K,
                intent=scenario.intent,
            )
            testimonial_evidence.append(
                TestimonialEvidence(
                    persona=scenario.persona,
                    intent=scenario.intent,
                    query=scenario.query,
                    expected_authority=scenario.expected_authority,
                    observed_top=[result.id for result in scenario_results],
                ),
            )

        return FrozenCorpusEvidence(
            corpus_documents=corpus_documents,
            indexed_documents=indexed_documents,
            queries=query_evidence,
            testimonials=testimonial_evidence,
            evidence=_observe_evidence(root, searcher),
        )
    finally:
        # Closed before the server it talks to stops.
        store.close()
