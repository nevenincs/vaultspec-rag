"""GPU-native embedding model wrapper for vault semantic search.

Uses sentence-transformers with Qwen3-Embedding-0.6B (1024d) for dense
embeddings and the pinned ModernBERT sparse adapter for sparse embeddings.
Requires CUDA GPU -- no CPU fallback.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, cast

from ._sparse_profile import SPARSE_DOCUMENT_MAX_LENGTH
from .config._types import EnvVar
from .job_control import timed_gpu_lock

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    import numpy as np
    from sentence_transformers import CrossEncoder, SentenceTransformer
    from torch import Tensor

    from ._gpu import AcceleratorContext
    from ._sparse_encoder import SparseModelAdapter
    from .config._settings import VaultSpecConfigWrapper

logger = logging.getLogger(__name__)

# transformers materialises model weights through a background thread pool by
# default (``spawn_materialize`` in ``core_model_loading``). On Windows that
# parallel load intermittently faults with a native access violation mid-
# materialisation - a torch storage race that crashes the whole process during
# any model load (dense, sparse, or the reranker), as seen under concurrent
# multi-root indexing and search. Deactivate the async path on Windows so
# weights materialise single-threaded and deterministically; an explicit
# operator-set value still wins. Linux (CI) keeps the faster parallel path.
if sys.platform == "win32":
    os.environ.setdefault(EnvVar.HF_DEACTIVATE_ASYNC_LOAD.value, "1")

__all__ = [
    "EmbeddingModel",
    "LazyReranker",
    "QueryEmbeddingCache",
    "SparseResult",
    "load_reranker",
]


@dataclass
class SparseResult:
    """Sparse embedding result compatible with Qdrant SparseVector interface.

    Wraps ModernBERT sparse COO tensor output into .indices / .values arrays
    that match the interface expected by VaultStore.hybrid_search.
    """

    indices: list[int]
    values: list[float]


class QueryEmbeddingCache:
    """Thread-safe LRU cache for query embeddings.

    Agents re-issue identical queries frequently; a hit skips both
    encoder forward passes and therefore the GPU lock acquisition.
    Keys pair the search surface with the cleaned query text; values
    hold the dense vector together with the sparse vector (or ``None``
    when sparse encoding was disabled at compute time). Entries are
    never invalidated - query embeddings depend only on the model.
    """

    def __init__(self, maxsize: int = 128) -> None:
        self._data: OrderedDict[
            tuple[str, str],
            tuple[np.ndarray, SparseResult | None],
        ] = OrderedDict()
        self._lock = threading.Lock()
        self._maxsize = max(1, maxsize)

    def get(
        self,
        key: tuple[str, str],
    ) -> tuple[np.ndarray, SparseResult | None] | None:
        """Return the cached entry for *key*, refreshing its recency.

        The sparse component is returned as a defensive copy so no
        caller can mutate the cached lists in place; the dense array is
        shared and treated as read-only by every consumer (callers
        serialize it via ``tolist()``).
        """
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            self._data.move_to_end(key)
            dense, sparse = entry
            if sparse is None:
                return (dense, None)
            return (
                dense,
                SparseResult(
                    indices=list(sparse.indices),
                    values=list(sparse.values),
                ),
            )

    def put(
        self,
        key: tuple[str, str],
        value: tuple[np.ndarray, SparseResult | None],
    ) -> None:
        """Insert *value* under *key*, evicting the least recent entry."""
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)


@dataclass(frozen=True, slots=True)
class EncodeBucket:
    """One contiguous sub-batch of an encode call's input texts.

    ``start``/``end`` are half-open indices into the text list the bucket
    was planned over. ``estimated_tokens`` is the bucket's planned
    activation footprint: item count times the padded (bucket-longest)
    per-item token estimate, the quantity a token budget bounds.
    """

    start: int
    end: int
    estimated_tokens: int


@dataclass(frozen=True, slots=True)
class EncodeBucketProgress:
    """Progress snapshot handed to the per-bucket encode callback.

    ``kind`` names the encoder the snapshot describes (``"dense"`` or
    ``"sparse"``); the two encodes hold independent ceilings and OOM
    counts, so an observer shared between them must read each series
    under its kind. ``items_done`` counts input texts whose embeddings
    are complete at the moment the callback fires: before the reported
    bucket for a ``"before"`` notification, including it for an
    ``"after"`` one. ``token_budget`` is the planning budget in effect
    for the bucket - it tightens when an OOM lowers the learned ceiling
    mid-call - and ``oom_count`` counts the CUDA OOMs absorbed so far
    within the call.
    """

    kind: str
    items_done: int
    items_total: int
    bucket_items: int
    bucket_estimated_tokens: int
    token_budget: int
    oom_count: int


def plan_encode_buckets(
    texts: Sequence[str],
    *,
    token_budget: int,
    chars_per_token: int,
    max_items: int,
    max_tokens_per_item: int | None = None,
) -> list[EncodeBucket]:
    """Partition texts into contiguous buckets bounded by a token budget.

    Activation memory for one encoder forward scales with items times the
    padded sequence length, so a fixed item count has an unbounded memory
    footprint: a batch of near-truncation-cap texts demands an order of
    magnitude more than the same count of short ones. Planning by
    estimated tokens bounds that footprint by construction.

    Each text's token count is estimated as ``ceil(len(text) /
    chars_per_token)`` (minimum 1); a bucket's footprint is its item count
    times its longest item's estimate, i.e. the padded cost the encoder
    actually pays. The scan is greedy and order-preserving: buckets are
    contiguous, their concatenation is exactly the input, and callers that
    feed a length-sorted list get length-homogeneous buckets, so the
    encode library's internal length sort becomes a no-op. A single text
    whose own estimate exceeds the budget forms its own bucket - the
    planner never drops input; the caller's OOM handling owns that risk.

    Args:
        texts: Input texts, already truncated to the embed character cap.
            Length-sorted input yields length-homogeneous buckets; the
            partition is correct (bounded, order-preserving, exhaustive)
            for any order.
        token_budget: Maximum estimated tokens per multi-item bucket.
        chars_per_token: Calibration divisor mapping characters to
            estimated tokens.
        max_items: Item-count cap per bucket, always enforced on top of
            the token budget.

    Returns:
        Ordered, contiguous, exhaustive buckets over ``texts``; empty for
        empty input.

    Raises:
        ValueError: If any bound is not a positive integer.
    """
    if token_budget <= 0:
        raise ValueError(f"token_budget must be a positive integer, got {token_budget}")
    if chars_per_token <= 0:
        raise ValueError(
            f"chars_per_token must be a positive integer, got {chars_per_token}"
        )
    if max_items <= 0:
        raise ValueError(f"max_items must be a positive integer, got {max_items}")

    buckets: list[EncodeBucket] = []
    start = 0
    count = 0
    padded = 0
    for index, text in enumerate(texts):
        estimate = max(1, -(-len(text) // chars_per_token))
        if max_tokens_per_item is not None:
            estimate = min(estimate, max_tokens_per_item)
        if count > 0:
            widened = max(padded, estimate)
            if count < max_items and widened * (count + 1) <= token_budget:
                padded = widened
                count += 1
                continue
            buckets.append(EncodeBucket(start, index, padded * count))
            start = index
        padded = estimate
        count = 1
    if count > 0:
        buckets.append(EncodeBucket(start, len(texts), padded * count))
    return buckets


@dataclass(frozen=True, slots=True)
class _BucketPlanContext:
    """One encode call's immutable planning inputs, shared across replans."""

    texts: list[str]
    token_budget: int
    chars_per_token: int
    max_items: int
    max_tokens_per_item: int | None = None

    def plan(self, token_budget: int, start: int = 0) -> list[EncodeBucket]:
        """Plan buckets for the texts from *start* onward under *token_budget*."""
        planned = plan_encode_buckets(
            self.texts[start:],
            token_budget=token_budget,
            chars_per_token=self.chars_per_token,
            max_items=self.max_items,
            max_tokens_per_item=self.max_tokens_per_item,
        )
        if start == 0:
            return planned
        return [
            EncodeBucket(
                start=sub.start + start,
                end=sub.end + start,
                estimated_tokens=sub.estimated_tokens,
            )
            for sub in planned
        ]


def _shrink_after_bucket_oom(
    ceiling: EncodeBatchCeiling,
    kind: str,
    context: _BucketPlanContext,
    buckets: list[EncodeBucket],
    index: int,
) -> tuple[int, list[EncodeBucket]]:
    """Learn from one bucket OOM and replan the remaining work under it.

    The failing bucket's estimated footprint lowers *ceiling*, and the
    texts from that bucket's start onward - the failing bucket plus the
    not-yet-encoded tail - are replanned under the lowered budget.
    Buckets before *index* are untouched, so their completed outputs are
    never re-encoded.

    Returns:
        The lowered token budget and the updated bucket list.
    """
    bucket = buckets[index]
    budget = ceiling.record_oom(bucket.estimated_tokens)
    logger.warning(
        "Accelerator OOM during %s encoding; discarding the failing %d-item bucket "
        "and replanning %d remaining items under token budget %d",
        kind,
        bucket.end - bucket.start,
        len(context.texts) - bucket.start,
        budget,
    )
    return budget, buckets[:index] + context.plan(budget, start=bucket.start)


def _joined_bucket_outputs(
    outputs: list[Tensor],
    *,
    accelerator: AcceleratorContext,
) -> Tensor:
    """Join per-bucket encode outputs into one on-device result.

    A single bucket is handed back exactly as the library produced it, so
    the common case pays no concatenation copy.
    """
    if len(outputs) == 1:
        return outputs[0]
    return cast(
        "Tensor",
        accelerator.torch.cat(outputs, dim=0),  # pyright: ignore[reportUnknownMemberType] - runtime torch module
    )


class EncodeBatchCeiling:
    """Learned CUDA encode ceiling in token units, persistent across calls.

    The ceiling is denominated in estimated token footprint - item count
    times padded per-item tokens, the quantity activation memory actually
    scales with - not in items. A per-count ceiling learned on one length
    regime is wrong for every other: a count that fits short texts OOMs on
    long ones, and an OOM on long texts clamps short batches that would
    fit. One token number is regime-aware by construction.

    Recovering the footprint inside a single call converges that call, but
    a ceiling that resets on return makes every subsequent call rediscover
    it: each rediscovery costs a discarded forward pass plus an allocator
    cache flush, and under sustained memory pressure that tax is paid on
    every slice of every job. The ceiling therefore lives on the model
    instance and clamps each call's planning budget to a footprint below
    the one that last failed.

    The ceiling must also recover: pinning it at its low-water mark forever
    would turn one transient memory squeeze into a permanent throughput
    loss. After enough successful calls at the ceiling, the next call
    probes double the ceiling, bounded by the requested budget. If the
    probe fails above the learned ceiling, the interval can grow up to
    the model's limit. A successful increase restores the initial interval.

    Thread-safe: encoding runs on the dedicated GPU consumer thread, but
    successive jobs may run on different threads, so the state is guarded
    by a lock for visibility rather than left to happenstance ordering.
    """

    #: Initial number of successes at the ceiling before probing upward.
    RECOVERY_SUCCESSES = 16

    def __init__(self, *, max_recovery_successes: int = RECOVERY_SUCCESSES) -> None:
        self._lock = threading.Lock()
        self._ceiling: int | None = None
        self._successes_at_ceiling = 0
        self._recovery_successes = self.RECOVERY_SUCCESSES
        self._max_recovery_successes = max_recovery_successes

    def clamp(self, requested: int) -> int:
        """Return the token budget a call should plan its buckets under."""
        with self._lock:
            if self._ceiling is None or requested <= self._ceiling:
                return requested
            if self._successes_at_ceiling >= self._recovery_successes:
                self._successes_at_ceiling = 0
                return min(requested, self._ceiling * 2)
            return self._ceiling

    def record_success(
        self, successful_tokens: int, *, padded_tokens_per_item: int = 0
    ) -> None:
        """Credit the largest successful bucket's estimated padded footprint."""
        with self._lock:
            if self._ceiling is None:
                return
            if successful_tokens > self._ceiling:
                self._ceiling = successful_tokens
                self._recovery_successes = self.RECOVERY_SUCCESSES
            # Discrete item packing can leave less than one item's headroom.
            if (
                successful_tokens >= self._ceiling
                or successful_tokens + padded_tokens_per_item > self._ceiling
            ):
                self._successes_at_ceiling += 1

    def record_oom(self, failing_tokens: int) -> int:
        """Learn from one OOM at the *failing_tokens* estimated footprint.

        The ceiling drops to half the footprint that failed - the failing
        estimate itself proved too large, so replanning at it would
        reproduce the same failing shape - and the recovery count restarts.

        Returns:
            The new ceiling, which is also the budget the caller should
            replan its remaining work under.
        """
        with self._lock:
            if self._ceiling is not None and failing_tokens > self._ceiling:
                self._recovery_successes = min(
                    self._recovery_successes * 2, self._max_recovery_successes
                )
            self._ceiling = max(1, failing_tokens // 2)
            self._successes_at_ceiling = 0
            return self._ceiling


def _check_rag_deps() -> AcceleratorContext:
    """Verify GPU RAG dependencies are installed.

    Raises:
        ImportError: If the CUDA inference dependencies are not installed.
        RuntimeError: If no CUDA GPU device is available.
    """
    from ._gpu import gpu_stack_missing_message, load_accelerator

    # The single centralized gate: import torch and assert a CUDA device,
    # failing hard on a CPU-only build rather than degrading to CPU compute.
    try:
        accelerator = load_accelerator()
    except ImportError as exc:
        raise ImportError(gpu_stack_missing_message("torch")) from exc

    import importlib.util

    if importlib.util.find_spec("sentence_transformers") is None:
        raise ImportError(gpu_stack_missing_message("sentence-transformers")) from None
    return accelerator


def load_reranker() -> CrossEncoder:
    """Construct the configured CrossEncoder reranker on the accelerator.

    The one construction path for the reranker. It loads in half precision,
    like the dense and sparse encoders: the reranker's forward pass is most of
    a search's time, and fp16 cuts it several-fold while moving calibrated
    scores by thousandths, too little to reorder a ranking. The sigmoid
    activation keeps scores in ``[0, 1]``.

    The weights come from the model cache and are checked before they are
    read. Nothing is downloaded here, whenever this first runs.

    Raises:
        ImportError: If the GPU inference dependencies are not installed.
        RuntimeError: If no supported accelerator is available.
        ModelSnapshotError: If the cache holds no snapshot of the reranker
            that passes its check. The text names the command to run.
    """
    from sentence_transformers import CrossEncoder

    from ._model_cache import loadable_snapshot
    from .config._settings import get_config, reranker_model_repo

    accelerator = _check_rag_deps()
    torch = accelerator.torch
    cfg = get_config()
    model = reranker_model_repo()
    # Constructed from the checked directory and inside the block that holds
    # its files, so what is read is what was checked. Returned only after the
    # block ends, which is where a file added during the load is caught.
    with loadable_snapshot(model.repo, revision=model.revision) as snapshot:
        reranker = CrossEncoder(
            str(snapshot.directory),
            device=accelerator.device,
            activation_fn=torch.nn.Sigmoid(),
            max_length=int(cfg.reranker_max_length),
            local_files_only=True,
            trust_remote_code=False,
            model_kwargs={"torch_dtype": torch.float16, "use_safetensors": True},
        )
    return reranker


class LazyReranker:
    """The one lazily loaded, cached reranker, loaded only under the GPU lock.

    Constructing the CrossEncoder materialises its weights on the device. That
    CUDA work must not overlap another root's forward pass or a second load on
    the one shared GPU, so the load runs under the process's GPU lock: the lock
    serialises the load against every forward pass and doubles as the
    once-only guard of the cache. Without a GPU lock (a standalone,
    single-tenant searcher) a private lock guards the cache instead.
    """

    def __init__(
        self,
        gpu_lock: threading.Lock | None,
        reranker: CrossEncoder | None = None,
        *,
        on_load: Callable[[CrossEncoder], None] | None = None,
    ) -> None:
        """Hold an optional pre-loaded reranker and the lock its load needs.

        Args:
            gpu_lock: The process's GPU lock, or ``None`` when the caller has
                no GPU serialisation.
            reranker: An already-loaded reranker to serve without loading.
            on_load: Called with each freshly loaded reranker while the lock
                is still held.
        """
        self._lock = gpu_lock if gpu_lock is not None else threading.Lock()
        self._reranker = reranker
        self._on_load = on_load

    @property
    def loaded(self) -> CrossEncoder | None:
        """Return the cached reranker, or ``None`` when none is loaded."""
        return self._reranker

    def get(self) -> CrossEncoder:
        """Return the cached reranker, loading it under the lock on first use.

        Raises:
            RuntimeError: If no CUDA GPU is available.
            ModelSnapshotError: If the model cache holds no snapshot of the
                reranker that passes its check.
        """
        reranker = self._reranker
        if reranker is not None:
            return reranker
        with timed_gpu_lock(self._lock):
            return self.load_locked()

    def load_locked(self) -> CrossEncoder:
        """Return the cached reranker, loading it; the caller holds the lock.

        Raises:
            RuntimeError: If the lock is not held, or no CUDA GPU is available.
            ModelSnapshotError: If the model cache holds no snapshot of the
                reranker that passes its check.
        """
        # A plain lock records no owner, so this proves only that someone
        # holds it; it still rejects a load reached with no lock at all.
        if not self._lock.locked():
            raise RuntimeError("the reranker loads only while the GPU lock is held")
        reranker = self._reranker
        if reranker is not None:
            return reranker
        from .config._settings import get_config

        reranker = load_reranker()
        self._reranker = reranker
        logger.info(
            "CrossEncoder reranker loaded on %s: %s",
            str(getattr(reranker, "device", "unknown")),
            get_config().reranker_model,
        )
        if self._on_load is not None:
            self._on_load(reranker)
        return reranker

    def clear(self) -> None:
        """Drop the cached reranker so its device memory can be released."""
        self._reranker = None


def _sparse_tensor_to_results(
    sparse_tensor: object,
    accelerator: AcceleratorContext,
) -> list[SparseResult]:
    """Convert a batch of ModernBERT sparse tensors to SparseResult list.

    The sparse adapter returns a pooled dense tensor. Each row
    is a sparse vector over the vocabulary. We extract non-zero indices
    and values for each document.

    Handles scipy sparse matrices, torch Tensors (dense, sparse COO,
    or sparse CSR), and numpy arrays.

    Args:
        sparse_tensor: Batch sparse embedding output from
            the sparse adapter. May be a scipy sparse matrix,
            torch.Tensor, or numpy ndarray.

    Returns:
        List of SparseResult, one per input row, with non-zero
        indices and their corresponding values.
    """
    torch = accelerator.torch

    tocsr = getattr(sparse_tensor, "tocsr", None)
    if tocsr is not None:
        # scipy sparse matrix
        csr = tocsr()
        results: list[SparseResult] = []
        for i in range(csr.shape[0]):
            row = csr.getrow(i)
            indices = cast("list[int]", row.indices.tolist())
            values = cast("list[float]", row.data.tolist())
            results.append(SparseResult(indices=indices, values=values))
        return results

    if isinstance(sparse_tensor, torch.Tensor):
        tensor = cast("Tensor", sparse_tensor)
        # One coalesced pass and a single device-to-host transfer for
        # the whole batch. Densifying a [batch x vocab] tensor and
        # looping per row costs a GPU sync per row and runs inside the
        # GPU lock on the indexing path.
        n_rows = int(tensor.shape[0])
        if tensor.is_sparse or tensor.is_sparse_csr:
            coo = (
                tensor.to_sparse_coo() if tensor.is_sparse_csr else tensor
            ).coalesce()
            joint = coo.indices().cpu()
            rows = cast("list[int]", joint[0].tolist())  # pyright: ignore[reportUnknownMemberType]  # torch Tensor.tolist() stub is incomplete
            cols = cast("list[int]", joint[1].tolist())  # pyright: ignore[reportUnknownMemberType]  # torch Tensor.tolist() stub is incomplete
            vals = cast("list[float]", coo.values().cpu().tolist())  # pyright: ignore[reportUnknownMemberType]  # torch Tensor.tolist() stub is incomplete
        else:
            nz = tensor.nonzero(as_tuple=False)
            picked = tensor[nz[:, 0], nz[:, 1]]
            nz_cpu = nz.cpu()
            rows = cast("list[int]", nz_cpu[:, 0].tolist())  # pyright: ignore[reportUnknownMemberType]  # torch Tensor.tolist() stub is incomplete
            cols = cast("list[int]", nz_cpu[:, 1].tolist())  # pyright: ignore[reportUnknownMemberType]  # torch Tensor.tolist() stub is incomplete
            vals = cast("list[float]", picked.cpu().tolist())  # pyright: ignore[reportUnknownMemberType]  # torch Tensor.tolist() stub is incomplete
        results = [SparseResult(indices=[], values=[]) for _ in range(n_rows)]
        for row, col, val in zip(rows, cols, vals, strict=True):
            entry = results[row]
            entry.indices.append(col)
            entry.values.append(val)
        return results

    # numpy array fallback
    import numpy as _np

    arr = _np.asarray(sparse_tensor)
    results = []
    for i in range(arr.shape[0]):
        row = arr[i]
        nz = row.nonzero()[0]
        indices = cast("list[int]", nz.tolist())
        values = cast("list[float]", row[nz].tolist())
        results.append(SparseResult(indices=indices, values=values))
    return results


class EmbeddingModel:
    """GPU-native embedding model using sentence-transformers.

    Dense: Qwen3-Embedding-0.6B (1024 dimensions, fp16, flash_attention_2)
    Sparse: the pinned ModernBERT sparse adapter (GPU-native learned sparse)

    Attributes:
        DEFAULT_DIMENSION: Embedding dimension for Qwen3-Embedding-0.6B.
        DEFAULT_BATCH_SIZE: Default encoding batch size.
        MAX_EMBED_CHARS: Maximum characters per document to embed.
        dimension: Actual embedding dimension.
        sparse_dimension: Actual sparse-model output dimension.
    """

    DEFAULT_DIMENSION = 1024
    DEFAULT_BATCH_SIZE = 64
    MAX_EMBED_CHARS = 8000

    @staticmethod
    def _default_encode_batch_size() -> int:
        """Return the configured inner sub-batch size for ``encode``.

        SentenceTransformer sorts each ``encode`` call's input by
        sequence length, then iterates ``encode_batch_size``-item
        sub-batches of the sorted list. A small value (default 8)
        keeps each sub-batch length-uniform and minimises padding
        waste on variable-length corpora.
        """
        from .config._settings import get_config

        return get_config().embedding_encode_batch_size

    @staticmethod
    def _default_max_embed_chars() -> int:
        """Return the configured max characters per document.

        Returns:
            Character limit from VaultSpecConfigWrapper.
        """
        from .config._settings import get_config

        return get_config().max_embed_chars

    @staticmethod
    def _load_dense_model(
        directory: str,
        model_kwargs: dict[str, object],
        cfg: object,
        *,
        device: str,
        pinned: bool,
    ) -> SentenceTransformer:
        """Construct the dense SentenceTransformer for the configured backend.

        *directory* is a snapshot that has already passed its check, and the
        model is built from it and from nothing fetched afterwards.

        The default backend is ``torch``. When ``dense_backend == "onnx"`` the
        model is loaded with the ONNX backend on ``CUDAExecutionProvider`` using
        the cached O4 file (``dense_onnx_file``). Any failure - missing
        ``optimum`` / ``onnxruntime-gpu``, export error, or a GPU provider that
        cannot load (e.g. the onnxruntime CUDA-12 vs torch CUDA-13 mismatch) -
        logs a warning and falls back to the torch construction, so a
        misconfigured backend never breaks indexing or search. The ONNX path is
        experimental and opt-in: selecting it requires
        ``sentence-transformers[onnx-gpu]`` in an onnxruntime-compatible CUDA
        environment.

        The ONNX backend is not attempted for a *pinned* model. A pinned
        snapshot holds exactly the files of the pinned release, which include
        no ONNX graph, and a graph produced or placed locally would be a file
        no committed digest covers.
        """
        from sentence_transformers import SentenceTransformer

        backend = str(getattr(cfg, "dense_backend", "torch") or "torch").lower()
        if backend == "onnx" and pinned:
            logger.warning(
                "The ONNX dense backend is not used with a pinned model, whose "
                "release contains no ONNX graph to verify; using the torch "
                "backend."
            )
        elif backend == "onnx" and device == "cuda":
            onnx_file = str(getattr(cfg, "dense_onnx_file", "onnx/model_O4.onnx"))
            try:
                try:
                    import importlib

                    # Pull CUDA libs from any nvidia-*-cu* site-packages so the
                    # CUDA provider can load even when torch ships a different
                    # CUDA minor (best-effort; safe no-op on older onnxruntime).
                    # Dynamic import: onnxruntime is an optional, operator-
                    # provided dependency, not a project requirement.
                    importlib.import_module("onnxruntime").preload_dlls()
                except Exception as exc:  # onnxruntime optional / preload varies
                    logger.debug("onnxruntime preload skipped: %s", exc)
                model = SentenceTransformer(
                    directory,
                    backend="onnx",
                    local_files_only=True,
                    trust_remote_code=False,
                    model_kwargs={
                        "provider": "CUDAExecutionProvider",
                        "file_name": onnx_file,
                    },
                    processor_kwargs={"padding_side": "left"},
                )
            except Exception:
                logger.warning(
                    "ONNX dense backend unavailable (file=%s); falling back to "
                    "the torch backend. Install sentence-transformers[onnx-gpu] "
                    "in an onnxruntime-compatible CUDA environment to enable it.",
                    onnx_file,
                    exc_info=True,
                )
            else:
                logger.info("Dense model loaded via ONNX backend (%s)", onnx_file)
                return model

        return SentenceTransformer(
            directory,
            device=device,
            local_files_only=True,
            trust_remote_code=False,
            model_kwargs=model_kwargs,
            processor_kwargs={"padding_side": "left"},
        )

    def __init__(self, model_name: str | None = None) -> None:
        """Load dense and sparse models onto GPU.

        Both come from the model cache and are checked before they are read.
        Nothing is downloaded here.

        Args:
            model_name: Override the dense embedding model name.
                Defaults to the configured model.

        Raises:
            ImportError: If sentence-transformers or torch not installed.
            RuntimeError: If no CUDA GPU is available.
            ModelSnapshotError: If the cache holds no snapshot of a model
                that passes its check. The text names the command to run.
        """
        accelerator = _check_rag_deps()
        torch = accelerator.torch
        self._accelerator = accelerator
        self._device = accelerator.device

        from ._model_cache import loadable_snapshot
        from .config._settings import dense_model_repo, get_config, sparse_model_repo

        cfg = get_config()
        dense = dense_model_repo(model_name)
        dense_name = dense.repo
        sparse_name = sparse_model_repo().repo
        os.environ.setdefault(EnvVar.DISABLE_SAFETENSORS_CONVERSION, "1")

        logger.info(
            "HF cache: %s",
            cfg.hf_cache_location,
        )

        # Weights are read from safetensors only. A pickle weight file is
        # executable content from whatever endpoint served it, so a model
        # that offers nothing else is refused instead of unpickled.
        model_kwargs: dict[str, object] = {
            "torch_dtype": torch.float16,
            "use_safetensors": True,
        }
        # Probe for flash_attention_2 before loading to avoid double model load
        try:
            import importlib.util

            if importlib.util.find_spec("flash_attn") is not None:
                model_kwargs["attn_implementation"] = "flash_attention_2"
            else:
                logger.info(
                    "flash_attention_2 not available, using default attention",
                )
        except ImportError:
            logger.info("flash_attention_2 not available, using default attention")

        t0 = time.perf_counter()
        # Built from the checked directory, inside the block that holds its
        # files. Leaving the block is where a file added during the load is
        # caught, so nothing below runs on a model built from a snapshot that
        # changed underneath it.
        with loadable_snapshot(dense.repo, revision=dense.revision) as snapshot:
            dense_model = self._load_dense_model(
                str(snapshot.directory),
                model_kwargs,
                cfg,
                device=accelerator.device,
                pinned=dense.pinned,
            )
        self._dense_model = dense_model
        # Cap the model's advertised max sequence length so the
        # processor truncates aggressively and the model never
        # allocates attention buffers for the 32 k context window.
        # ``max_embed_chars=8000`` truncates raw text to ~2000 BPE
        # tokens for Qwen3, so 2048 is the right ceiling. #68
        # wall-clock work.
        max_seq_len = (
            cfg.embedding_max_seq_length
            if hasattr(cfg, "embedding_max_seq_length")
            else 2048
        )
        try:
            self._dense_model.max_seq_length = int(max_seq_len)
        except Exception:  # defensive setattr - old st versions vary
            logger.warning("Could not set dense model max_seq_length=%d", max_seq_len)
        logger.info(
            "Dense model loaded in %.2fs (max_seq_length=%d)",
            time.perf_counter() - t0,
            int(max_seq_len),
        )

        # Every consumer of the sparse model already asks whether sparse is
        # enabled before reaching for it: the streaming indexer guards its
        # encode on ``sparse_enabled``, the searcher passes ``None`` instead of
        # a sparse query vector, and ``effective_sparse_dim`` returns the
        # placeholder width 1 without touching the model at all. Loading it
        # regardless was the one place that did not ask, so a deployment with
        # sparse off still put ModernBERT sparse on the device and held its VRAM for the
        # process lifetime - and resident VRAM is exactly what the indexing CUDA
        # ceiling is derived net of, so the unused model narrowed every budget
        # computed after it.
        if not bool(cfg.sparse_enabled):
            self._sparse_model = None
            self.sparse_dimension = None
            logger.info("Sparse model not loaded: sparse vectors are disabled")
        else:
            self._load_sparse_model(sparse_name)

        self._init_encode_state(cfg)

        logger.info(
            "Embedding models loaded on %s (dense=%s, sparse=%s, dense_dim=%d, "
            "sparse_dim=%s)",
            accelerator.name,
            dense_name,
            sparse_name if self._sparse_model is not None else "disabled",
            self.dimension,
            self.sparse_dimension,
        )

    def _init_encode_state(self, cfg: VaultSpecConfigWrapper) -> None:
        """Set the encode state that does not depend on which weights loaded.

        Everything here is derived from configuration rather than from a
        loaded model, so it is the whole of what an instance needs before
        an encode call is legal. Keeping it in one method keeps those knobs
        together: a missing one surfaces as an attribute error several
        frames inside a bucket plan, far from the assignment that was never
        made.
        """
        self.dimension: int = (
            cfg.embedding_dimension
            if hasattr(cfg, "embedding_dimension")
            else self.DEFAULT_DIMENSION
        )
        self.query_cache = QueryEmbeddingCache()
        self._dense_batch_ceiling = EncodeBatchCeiling()
        # A failed SPLADE probe discards a vocabulary-wide forward. Give it
        # more time before retrying that footprint under persistent pressure.
        self._sparse_batch_ceiling = EncodeBatchCeiling(max_recovery_successes=128)
        # Bucket-planning knobs: the per-call token budget the learned
        # ceilings clamp, and the chars-to-tokens estimate divisor. The
        # learned ceiling - not the estimate - stays the safety authority.
        self._encode_token_budget: int = int(cfg.embedding_encode_token_budget)
        self._sparse_encode_token_budget: int = int(
            cfg.embedding_sparse_encode_token_budget
        )
        self._encode_chars_per_token: int = int(cfg.embedding_encode_chars_per_token)
        # The device bounds a sparse forward's activation memory under.
        self._cuda_ceiling_mib: float = float(cfg.index_cuda_ceiling_mib)
        self._cuda_headroom_mib: float = float(cfg.index_cuda_headroom_mib)
        self._cuda_allocator_fraction: float = float(cfg.index_cuda_allocator_fraction)

    def _sparse_token_budget(self) -> int:
        """Return the token budget this call's sparse buckets plan under.

        The planner's token is a proxy for activation memory, and the sparse
        head makes each token far more expensive than a dense one. The
        configured budget is therefore only an upper bound. It is cut to the
        padded tokens whose reserved forward peak fits what the device can
        still give this process. Off a readable CUDA device the configured
        budget stands, and the learned ceiling stays the safety authority.
        """
        from ._sparse_encoder import sparse_activation_bytes_per_token
        from ._units import mib_to_bytes
        from .memory_probe import cuda_activation_allowance_mib

        configured = self._sparse_encode_token_budget
        allowance_mib = cuda_activation_allowance_mib(
            configured_ceiling_mib=self._cuda_ceiling_mib,
            headroom_mib=self._cuda_headroom_mib,
            allocator_fraction=self._cuda_allocator_fraction,
        )
        if allowance_mib is None:
            return configured
        fitting = mib_to_bytes(allowance_mib) // sparse_activation_bytes_per_token()
        return max(1, min(configured, fitting))

    def _require_sparse_model(self) -> SparseModelAdapter:
        """Return the loaded ModernBERT sparse model, or say plainly why there is none.

        Reaching a sparse encode with sparse disabled means a caller skipped the
        ``sparse_enabled`` check every other call path makes. That is a wiring
        bug, and it should name itself rather than surface as an attribute error
        on ``None`` several frames deeper.
        """
        if self._sparse_model is None:
            raise RuntimeError(
                "sparse encoding was requested while sparse vectors are "
                "disabled; the sparse model was never loaded"
            )
        return self._sparse_model

    def _load_sparse_model(self, sparse_name: str) -> None:
        """Load the pinned sparse adapter and record its output width."""
        from ._model_cache import loadable_snapshot
        from ._sparse_encoder import SparseModelAdapter, require_reviewed_sparse_model
        from .config._settings import sparse_model_repo

        # Refused before the cache is consulted: another sparse repository
        # is refused for what it is, not for being absent.
        require_reviewed_sparse_model(sparse_name)
        model = sparse_model_repo()
        t0 = time.perf_counter()
        with loadable_snapshot(model.repo, revision=model.revision) as snapshot:
            adapter = SparseModelAdapter(
                sparse_name, snapshot=snapshot, accelerator=self._accelerator
            )
        self._sparse_model = adapter
        self.sparse_dimension = self._sparse_model.get_embedding_dimension()
        logger.info(
            "Sparse model loaded in %.2fs (dimension=%d)",
            time.perf_counter() - t0,
            self.sparse_dimension,
        )

    @property
    def device(self) -> str:
        """Return the current device string ('cuda').

        Returns:
            Device string, always ``"cuda"``.
        """
        return self._device

    def _dense_encode_call(self, bucket_texts: list[str]) -> Tensor:
        """Run one library encode call over one bucket as a single forward.

        The bucket is passed as one ``encode`` sub-batch (``batch_size``
        equal to the bucket's item count), so the library's internal
        sub-batch loop degenerates to exactly one forward pass and its
        internal length sort is a no-op for the length-homogeneous
        buckets the planner produces.
        """
        return self._dense_model.encode(  # pyright: ignore[reportUnknownMemberType]  # sentence_transformers encode overloads are partially stubbed
            bucket_texts,
            batch_size=max(1, len(bucket_texts)),
            show_progress_bar=False,
            normalize_embeddings=True,
            convert_to_numpy=False,
            convert_to_tensor=True,
        )

    def _run_bucketed_encode[T](
        self,
        context: _BucketPlanContext,
        *,
        ceiling: EncodeBatchCeiling,
        kind: str,
        encode_bucket: Callable[[list[str]], T],
        on_bucket: Callable[[str, EncodeBucketProgress], None] | None,
    ) -> list[T]:
        """Drive one encode call's planned buckets under the learned ceiling.

        The texts in *context* are partitioned by
        :func:`plan_encode_buckets` under the configured token budget
        clamped by *ceiling*, and ``encode_bucket`` runs each bucket as
        exactly one model forward, owning its own GPU-lock hold. A CUDA
        OOM discards only the failing bucket: completed bucket outputs
        are retained, the allocator cache is flushed (only on a real
        OOM), the ceiling learns the failing footprint, and the failing
        bucket plus the not-yet-encoded remainder are replanned under
        the lowered budget. A single-text bucket that OOMs cannot shrink
        and re-raises.

        Callback contract: ``on_bucket`` fires on the encoding thread,
        outside any GPU-lock hold - once with ``"before"`` immediately
        ahead of the bucket's forward seeking the lock (every attempt,
        including replanned retries after an OOM), and once with
        ``"after"`` when the bucket's forward has completed and the lock
        is released, carrying the updated done-count. A failing attempt
        therefore produces a ``"before"`` without an ``"after"``. The
        callback must be fast and must not raise.

        Returns:
            One ``encode_bucket`` result per successfully encoded
            bucket, in input order.
        """
        budget = ceiling.clamp(context.token_budget)
        buckets = context.plan(budget)
        outputs: list[T] = []
        oom_count = 0
        index = 0
        largest_successful_bucket = 0
        successful_item_tokens = 0
        while index < len(buckets):
            bucket = buckets[index]
            bucket_texts = context.texts[bucket.start : bucket.end]
            if on_bucket is not None:
                on_bucket(
                    "before",
                    EncodeBucketProgress(
                        kind=kind,
                        items_done=bucket.start,
                        items_total=len(context.texts),
                        bucket_items=len(bucket_texts),
                        bucket_estimated_tokens=bucket.estimated_tokens,
                        token_budget=budget,
                        oom_count=oom_count,
                    ),
                )
            try:
                encoded = encode_bucket(bucket_texts)
            except BaseException as exc:
                if not self._accelerator.is_out_of_memory(exc):
                    raise
                self._accelerator.release_cache()
                oom_count += 1
                largest_successful_bucket = 0
                successful_item_tokens = 0
                if bucket.end - bucket.start <= 1:
                    raise
                budget, buckets = _shrink_after_bucket_oom(
                    ceiling,
                    kind,
                    context,
                    buckets,
                    index,
                )
                continue
            outputs.append(encoded)
            item_tokens = bucket.estimated_tokens // (bucket.end - bucket.start)
            if bucket.estimated_tokens > largest_successful_bucket:
                largest_successful_bucket = bucket.estimated_tokens
                successful_item_tokens = item_tokens
            elif bucket.estimated_tokens == largest_successful_bucket:
                successful_item_tokens = max(successful_item_tokens, item_tokens)
            if on_bucket is not None:
                on_bucket(
                    "after",
                    EncodeBucketProgress(
                        kind=kind,
                        items_done=bucket.end,
                        items_total=len(context.texts),
                        bucket_items=len(bucket_texts),
                        bucket_estimated_tokens=bucket.estimated_tokens,
                        token_budget=budget,
                        oom_count=oom_count,
                    ),
                )
            index += 1
        ceiling.record_success(
            largest_successful_bucket,
            padded_tokens_per_item=successful_item_tokens,
        )
        return outputs

    def _encode_dense_bucket(
        self,
        bucket_texts: list[str],
        gpu_lock: threading.Lock | None,
    ) -> Tensor:
        """Run one bucket as one dense forward, holding the GPU lock across it.

        Nothing but the forward is inside the hold. The peak capture
        brackets it in the same hold, so the captured peak attributes that
        forward's demand to the calling job alone.
        """
        from .memory_probe import cuda_forward_peak_capture

        with timed_gpu_lock(gpu_lock), cuda_forward_peak_capture():
            return self._dense_encode_call(bucket_texts)

    def encode_documents_on_device(
        self,
        texts: list[str],
        *,
        batch_size: int | None = None,
        gpu_lock: threading.Lock | None = None,
        on_bucket: Callable[[str, EncodeBucketProgress], None] | None = None,
    ) -> Tensor:
        """Encode documents bucket by bucket, retaining the result on CUDA.

        Index streaming calls this and performs the single device-to-host
        transfer once it returns. Bucket planning, OOM-scoped retry, and
        the ``on_bucket`` callback contract are owned by
        :meth:`_run_bucketed_encode`, driving the dense token ceiling;
        this method contributes the dense forward itself. Each planned
        bucket's forward holds ``gpu_lock`` independently, so concurrent
        searches on the shared device wait for at most one bucket, never a
        whole slice, and each bucket's peak capture lives inside that same
        hold.
        """
        if batch_size is None:
            batch_size = self._default_encode_batch_size()

        max_chars = self._default_max_embed_chars()
        truncated = [t[:max_chars] for t in texts]
        if not truncated:
            # No forward runs; the library owns the canonical empty
            # result shape.
            return self._dense_encode_call(truncated)

        def encode_bucket(bucket_texts: list[str]) -> Tensor:
            return self._encode_dense_bucket(bucket_texts, gpu_lock)

        outputs = self._run_bucketed_encode(
            _BucketPlanContext(
                texts=truncated,
                token_budget=self._encode_token_budget,
                chars_per_token=self._encode_chars_per_token,
                max_items=batch_size,
            ),
            ceiling=self._dense_batch_ceiling,
            kind="dense",
            encode_bucket=encode_bucket,
            on_bucket=on_bucket,
        )
        return _joined_bucket_outputs(outputs, accelerator=self._accelerator)

    #: Task-specific instruction prompts for the dense encoder. Qwen3
    #: embeddings are instruction-tuned: telling the model what kind of
    #: corpus the query targets measurably improves retrieval. Keys are
    #: search surfaces; ``None``/unknown falls back to the model's
    #: built-in generic ``query`` prompt.
    QUERY_PROMPTS: ClassVar[dict[str, str]] = {
        "vault": (
            "Instruct: Given a documentation search query, retrieve "
            "relevant project documentation passages that answer the "
            "query\nQuery: "
        ),
        "code": (
            "Instruct: Given a code search query, retrieve relevant "
            "source code snippets that implement or relate to it"
            "\nQuery: "
        ),
        "document": (
            "Instruct: Given a document search query, retrieve relevant "
            "passages from explicitly indexed source documents"
            "\nQuery: "
        ),
    }

    def encode_query(self, query: str, *, surface: str | None = None) -> np.ndarray:
        """Encode a search query as a dense embedding on GPU.

        Uses Qwen3's instruction-based encoding: a surface-specific
        instruction when *surface* names one, otherwise the model's
        built-in generic query prompt.

        Args:
            query: Natural language query string.
            surface: Target corpus kind (``"vault"``, ``"code"``, or
                ``"document"``),
                or ``None`` for the generic prompt.

        Returns:
            numpy array of shape ``(dimension,)`` with normalized embedding.

        Raises:
            torch.cuda.OutOfMemoryError: If the GPU runs out of memory.
        """
        import numpy as np

        prompt = self.QUERY_PROMPTS.get(surface) if surface else None
        if prompt is not None:
            embeddings = self._dense_model.encode(  # pyright: ignore[reportUnknownMemberType]  # sentence_transformers encode overloads are partially stubbed
                [query],
                prompt=prompt,
                show_progress_bar=False,
                normalize_embeddings=True,
            )
        else:
            embeddings = self._dense_model.encode(  # pyright: ignore[reportUnknownMemberType]  # sentence_transformers encode overloads are partially stubbed
                [query],
                prompt_name="query",
                show_progress_bar=False,
                normalize_embeddings=True,
            )
        return np.asarray(embeddings[0], dtype=np.float32)

    def encode_documents_sparse(
        self,
        texts: list[str],
        *,
        batch_size: int | None = None,
        gpu_lock: threading.Lock | None = None,
        on_bucket: Callable[[str, EncodeBucketProgress], None] | None = None,
    ) -> list[SparseResult]:
        """Encode documents as ModernBERT sparse vectors bucket by bucket.

        Bucket planning, OOM-scoped retry, and the ``on_bucket`` callback
        contract are owned by :meth:`_run_bucketed_encode`, driving the
        sparse token ceiling; this method contributes the sparse forward
        itself (:meth:`_encode_sparse_batch`).

        Args:
            texts: List of document texts.
            batch_size: Item-count cap per planned encode bucket,
                applied on top of the token budget. Defaults to
                :meth:`_default_encode_batch_size` (config
                ``embedding_encode_batch_size``).
            gpu_lock: Optional process-wide GPU lock. Each bucket
                forward holds it independently; device-to-host transfer,
                sparse conversion, and result mapping run after release.
            on_bucket: Per-bucket boundary callback observing progress,
                the live token budget, and the running OOM count under
                the contract documented on :meth:`_run_bucketed_encode`.

        Returns:
            List of SparseResult objects with .indices and .values, in
            input order.

        Raises:
            torch.cuda.OutOfMemoryError: If a single-text bucket still
                fails after the allocator cache is flushed.
        """
        if batch_size is None:
            batch_size = self._default_encode_batch_size()
        if batch_size <= 0:
            raise ValueError(f"batch_size must be a positive integer, got {batch_size}")

        max_chars = self._default_max_embed_chars()
        truncated = [t[:max_chars] for t in texts]
        if not truncated:
            return []

        order = sorted(range(len(truncated)), key=lambda index: len(truncated[index]))
        grouped = [truncated[index] for index in order]

        def encode_bucket(bucket_texts: list[str]) -> list[SparseResult]:
            return self._encode_sparse_batch(bucket_texts, gpu_lock)

        bucket_results = self._run_bucketed_encode(
            _BucketPlanContext(
                texts=grouped,
                token_budget=self._sparse_token_budget(),
                chars_per_token=self._encode_chars_per_token,
                max_items=batch_size,
                max_tokens_per_item=SPARSE_DOCUMENT_MAX_LENGTH,
            ),
            ceiling=self._sparse_batch_ceiling,
            kind="sparse",
            encode_bucket=encode_bucket,
            on_bucket=on_bucket,
        )
        grouped_results = [result for bucket in bucket_results for result in bucket]
        restored = [SparseResult([], []) for _ in truncated]
        for index, result in zip(order, grouped_results, strict=True):
            restored[index] = result
        return restored

    def _encode_sparse_batch(
        self,
        bucket_texts: list[str],
        gpu_lock: threading.Lock | None,
    ) -> list[SparseResult]:
        """Run one bucket as one sparse forward, converting outside the GPU lock.

        CPU tokenization runs before locking; one pooled forward runs under
        the lock and result transfer/conversion run after release.
        """
        from .memory_probe import cuda_forward_peak_capture

        sparse_model = self._require_sparse_model()
        prepared = sparse_model.prepare(bucket_texts, kind="document")
        with timed_gpu_lock(gpu_lock), cuda_forward_peak_capture():
            accelerator_tensor = sparse_model.forward(prepared)
        cpu_tensor = accelerator_tensor.cpu()
        del accelerator_tensor
        return _sparse_tensor_to_results(cpu_tensor, self._accelerator)

    def encode_query_sparse(
        self, query: str, *, gpu_lock: threading.Lock | None = None
    ) -> SparseResult:
        """Encode a search query as a ModernBERT sparse vector on GPU.

        Args:
            query: Natural language query string.

        Returns:
            SparseResult with .indices and .values.

        Raises:
            torch.cuda.OutOfMemoryError: If the GPU runs out of memory.
        """
        max_chars = self._default_max_embed_chars()
        model = self._require_sparse_model()
        prepared = model.prepare([query[:max_chars]], kind="query")
        with timed_gpu_lock(gpu_lock):
            accelerator_tensor = model.forward(prepared)
        sparse_tensor = accelerator_tensor.cpu()
        del accelerator_tensor
        results = _sparse_tensor_to_results(sparse_tensor, self._accelerator)
        return results[0]
