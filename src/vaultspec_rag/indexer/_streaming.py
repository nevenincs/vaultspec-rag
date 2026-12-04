"""Streaming embed-and-upsert helpers shared by both indexers.

Encodes dense + sparse vectors slice-by-slice and upserts each slice
immediately, flushing the CUDA caching allocator at every boundary to
keep peak memory bounded (the #68 RSS-leak fix).
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Protocol, cast, runtime_checkable

from ..job_control import NO_RUN_CONTROL, RunControlSignal
from ..logging_config import log_event
from ._index_lifecycle import INDEX_EVENT_NAMESPACE
from ._slicing import (
    code_embed_text,
    document_embed_text,
    vault_embed_text,
)
from ._streaming_types import (
    CodeSliceRequest,
    CpuTransferable,
    DenseRowIterable,
    DocumentSliceRequest,
    ListConvertible,
    SparseVectorLike,
    StoreMutationLifecycle,
    VaultStreamRequest,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from contextlib import AbstractContextManager

    from .._store_models import (
        CodeChunk,
        DocumentChunk,
        VaultChunk,
    )
    from .._store_writes import StoreWritePolicy
    from ..embeddings import EmbeddingModel, EncodeBucketProgress
    from ..job_control import RunControl
    from ..memory_probe import MemoryProbe
    from ..progress import ProgressReporter
    from ..store_runtime import VaultStore
    from ._reuse import DonorReuseContext

logger = logging.getLogger(__name__)

__all__ = [
    "EncodeBucketReporter",
    "StoreWriteTask",
    "UnsettledStoreWriterError",
    "_SliceWriter",
    "_release_cuda_cache",
    "_stream_encode_and_upsert_vault",
    "encode_and_upsert_code_slice",
    "encode_and_upsert_document_slice",
    "execute_store_mutation",
    "report_forward_entry",
    "report_forward_exit",
]

# Polling bound for every wait against the writer-side queue, so cooperative
# control and failure checks run between bounded blocking attempts.
_WRITER_POLL_SECONDS = 0.1

# Upper bound on how long writer shutdown waits for the writer thread to
# settle its next task. Generous for any healthy store write and its ledger
# transitions yet finite, so a wedged call escalates to a raised error
# instead of hanging the encoding thread under the indexer's writer lock.
_WRITER_SHUTDOWN_TIMEOUT_S = 300.0

# A store mutation taking at least this long is logged with its per-stage
# breakdown at warning level; faster ones log at debug.
_SLOW_STORE_MUTATION_SECONDS = 10.0

# Bound queued handoffs; code also counts active work against its encode slots.
_WRITER_MAX_PENDING_SLICES = 2


# Conservative 64-bit CPython lifetime estimates. A dense element exists once
# in the float32 encode output and once as a Python float/list slot while the
def _release_cuda_cache() -> None:
    """Return unused accelerator caching-allocator blocks to the backend.

    Called between embedding slices to prevent the allocator from
    growing unboundedly as per-batch activation buffers accumulate -
    the root cause of the 24 GB RSS leak documented in issue #68.
    Safe no-op when torch is unavailable.

    A process that never imported torch holds no allocator blocks, so it
    returns before the accelerator is asked for: resolving one claims the
    machine's GPU first, and a flush must never be what takes ownership.
    """
    import sys

    if "torch" not in sys.modules:
        return

    from .._gpu import load_accelerator

    try:
        accelerator = load_accelerator()
    except (ImportError, RuntimeError) as exc:
        logger.debug("accelerator cache flush skipped: %s", exc)
        return
    accelerator.release_cache()


def _transfer_to_cpu(value: object) -> object:
    """Return ``value`` on CPU when it exposes the tensor ``cpu`` protocol.

    Ordinary dense callers receive a CPU NumPy array. Index streaming requests
    an accelerator tensor and crosses this boundary immediately after the
    encoder releases its last per-bucket ``gpu_lock`` hold. The structural
    check keeps both forms lazy without adding an eager Torch import to this
    module.
    """
    if isinstance(value, CpuTransferable):
        return value.cpu()
    return value


def _dense_rows(value: object) -> Iterable[object]:
    """Validate and expose rows from a CPU dense-embedding result."""
    if not isinstance(value, DenseRowIterable):
        msg = f"dense encoder returned a non-iterable result: {type(value).__name__}"
        raise TypeError(msg)
    return value


def _dense_vector_to_list(value: object) -> list[float]:
    """Map one already-transferred dense row to the store's list shape."""
    cpu_value = _transfer_to_cpu(value)
    if isinstance(cpu_value, list):
        return cast("list[float]", cpu_value)
    if not isinstance(cpu_value, ListConvertible):
        msg = (
            "dense encoder row cannot be converted to a list: "
            f"{type(cpu_value).__name__}"
        )
        raise TypeError(msg)
    values = cpu_value.tolist()
    if not isinstance(values, list):
        msg = f"dense encoder row produced {type(values).__name__}, expected list"
        raise TypeError(msg)
    return cast("list[float]", values)


def _release_vector_fields(
    chunks: Iterable[CodeChunk | DocumentChunk | VaultChunk],
) -> None:
    """Release vector-bearing fields retained by chunk objects."""
    for chunk in chunks:
        chunk.vector.clear()
        chunk.sparse_indices.clear()
        chunk.sparse_values.clear()


def _populate_vector_fields(
    chunks: Sequence[CodeChunk | DocumentChunk | VaultChunk],
    dense_cpu: object,
    sparse: Iterable[SparseVectorLike | None],
) -> None:
    """Attach already-CPU dense and sparse rows to one bounded chunk slice."""
    for chunk, vec, sparse_row in zip(
        chunks,
        _dense_rows(dense_cpu),
        sparse,
        strict=True,
    ):
        chunk.vector = _dense_vector_to_list(vec)
        if sparse_row is None:
            chunk.sparse_indices = []
            chunk.sparse_values = []
            continue
        chunk.sparse_indices = list(sparse_row.indices)
        chunk.sparse_values = list(sparse_row.values)


def _adopt_donor_vectors(
    reuse: DonorReuseContext,
    chunks: Sequence[CodeChunk | DocumentChunk | VaultChunk],
    slice_texts: list[str],
    *,
    sparse_enabled: bool,
) -> tuple[Sequence[CodeChunk | DocumentChunk | VaultChunk], list[str]]:
    """Adopt verified donor vectors and return only the miss sub-slice.

    Runs on the calling consumer thread, strictly before (and outside) any
    ``gpu_lock`` acquisition. Hits leave this function already carrying
    their store-ready vector fields; the returned chunk/text pair stays
    position-aligned because both sides are filtered by the same hit mask
    under one strict zip - the alignment invariant the later
    ``_populate_vector_fields`` strict zip then preserves for the misses.
    """
    hit_mask = reuse.adopt_verified_vectors(chunks, sparse_required=sparse_enabled)
    if not any(hit_mask):
        return chunks, slice_texts
    misses = [
        (chunk, text)
        for chunk, text, hit in zip(chunks, slice_texts, hit_mask, strict=True)
        if not hit
    ]
    return [chunk for chunk, _text in misses], [text for _chunk, text in misses]


@dataclass(frozen=True, slots=True)
class _VectorEncodeRequest:
    """All model and lifecycle inputs for one bounded vector encode."""

    chunks: Sequence[CodeChunk | DocumentChunk | VaultChunk]
    slice_texts: list[str]
    model: EmbeddingModel
    gpu_lock: threading.Lock | None
    sparse_enabled: bool
    encode_batch_size: int | None
    after_encode: Callable[[], None] | None = None
    # Forward-pass boundary callbacks, called with the pass kind ("dense" or
    # "sparse"). ``before_forward`` fires on the encoding thread immediately
    # before the first bucket forward seeks the GPU lock, so an in-flight
    # encode - the only activity inside a slice - is observable while it
    # runs, not only after.
    before_forward: Callable[[str], None] | None = None
    after_forward: Callable[[str], None] | None = None
    # Per-bucket encode boundary callback. The dense and sparse encoders each
    # split the slice into token-budgeted buckets and call this at every
    # boundary, so the reporting it drives resolves inside a slice rather
    # than only at its edges.
    on_encode_bucket: Callable[[str, EncodeBucketProgress], None] | None = None
    on_cuda_oom: Callable[[BaseException], None] | None = None
    reuse: DonorReuseContext | None = None


def _notify_forward_boundary(
    callback: Callable[[str], None] | None,
    kind: str,
) -> None:
    """Fire one optional forward-boundary callback."""
    if callback is not None:
        callback(kind)


def _encode_slice_vector_fields(request: _VectorEncodeRequest) -> None:
    """Populate one bounded slice, dropping all array/tensor owners on return."""
    # Both stay local: the donor adoption below rebinds them to the miss
    # sub-slice, and the ``finally`` drops that slice's owners.
    chunks = request.chunks
    slice_texts = request.slice_texts
    reuse = request.reuse
    if reuse is not None:
        chunks, slice_texts = _adopt_donor_vectors(
            reuse,
            chunks,
            slice_texts,
            sparse_enabled=request.sparse_enabled,
        )
        if not chunks:
            # Every point was adopted from a donor: no forward pass runs and
            # the GPU is never touched for this slice. ``after_encode`` still
            # fires so caller-side accounting (memory-probe checkpoints)
            # stays balanced; ``after_forward`` does not, because no forward
            # happened.
            if request.after_encode is not None:
                request.after_encode()
            return
    encode_started = time.perf_counter()
    dense_device: object | None = None
    dense_cpu: object | None = None
    sparse: Iterable[SparseVectorLike | None] | None = None
    try:
        _notify_forward_boundary(request.before_forward, "dense")
        # The model brackets each planned encode bucket's forward with its
        # own GPU-lock hold, so a concurrent search on the shared device
        # waits for at most one bucket, never a whole slice.
        dense_device = request.model.encode_documents_on_device(
            slice_texts,
            batch_size=request.encode_batch_size,
            gpu_lock=request.gpu_lock,
            on_bucket=request.on_encode_bucket,
        )
        _notify_forward_boundary(request.after_forward, "dense")
        dense_cpu = _transfer_to_cpu(dense_device)
        dense_device = None
        if request.sparse_enabled:
            _notify_forward_boundary(request.before_forward, "sparse")
            sparse = request.model.encode_documents_sparse(
                slice_texts,
                batch_size=request.encode_batch_size,
                gpu_lock=request.gpu_lock,
                on_bucket=request.on_encode_bucket,
            )
            _notify_forward_boundary(request.after_forward, "sparse")
        else:
            sparse = [None] * len(slice_texts)
        if request.after_encode is not None:
            request.after_encode()
        _populate_vector_fields(chunks, dense_cpu, sparse)
        if reuse is not None:
            reuse.stats.record_encode(
                time.perf_counter() - encode_started,
                len(chunks),
            )
    except Exception as exc:
        from .._gpu import load_accelerator

        try:
            accelerator = load_accelerator()
        except (ImportError, RuntimeError):
            accelerator = None
        if (
            request.on_cuda_oom is not None
            and accelerator is not None
            and accelerator.is_out_of_memory(exc)
        ):
            request.on_cuda_oom(exc)
        raise
    finally:
        # Chunk fields own the store-ready lists. Drop accelerator/CPU arrays
        # and the embedding-text copies before Qdrant builds point models.
        del dense_device
        del dense_cpu
        del sparse
        del slice_texts


@dataclass(slots=True)
class StoreWriteTask:
    """One ordered storage hand-off from the encoding thread.

    ``write`` performs only the external mutation. The optional lifecycle is
    applied around it by the writer, so intent is durable before the store is
    touched and acknowledgement is durable before vector fields are released.
    """

    write: Callable[[], None]
    release: Callable[[], None]
    mutation_lifecycle: StoreMutationLifecycle | None = None
    after_acknowledgement: Callable[[], None] | None = None
    before_mutation: Callable[[], None] | None = None


def execute_store_mutation(
    write: Callable[[], None],
    lifecycle: StoreMutationLifecycle | None,
    *,
    after_acknowledgement: Callable[[], None] | None = None,
) -> None:
    """Bracket one store call with its durable receipt transitions.

    A prepare reporting nothing left to apply skips the store call: the bytes
    are already there and writing them again would be the collection-wide work
    this path exists to avoid. The acknowledgement still runs, and must. It is
    what records the storage-confirmed unit and the file state the published
    proof is built from, and the state that gets here is precisely the one
    where those may be missing - a mutation applied by an attempt that died
    before confirming it. Skipping the acknowledgement there would drop the
    file from the evidence and publish a breadth short of what storage holds.
    """
    clock = _StageClock()
    try:
        if lifecycle is not None:
            should_apply = lifecycle.prepare()
            clock.lap("prepare")
            if not isinstance(should_apply, bool):  # pyright: ignore[reportUnnecessaryIsInstance] - callback boundary
                raise TypeError("mutation lifecycle prepare must return a bool")
            if not should_apply:
                if after_acknowledgement is not None:
                    after_acknowledgement()
                    clock.lap("after_acknowledgement")
                return
        write()
        clock.lap("store_write")
        if lifecycle is not None:
            lifecycle.mark_applied()
            if lifecycle.confirm_when_stored:
                lifecycle.confirm()
            clock.lap("acknowledge")
        if after_acknowledgement is not None:
            after_acknowledgement()
            clock.lap("after_acknowledgement")
    finally:
        clock.report()


class _StageClock:
    """Per-stage wall time of one store mutation.

    The store call is one stage of several. The durable receipt transitions
    around it can wait on a contended run ledger, so a mutation that is slow
    while the store answers promptly is attributable to the stage that held it.
    """

    __slots__ = ("_last", "_stages", "_started")

    def __init__(self) -> None:
        self._started = time.perf_counter()
        self._last = self._started
        self._stages: dict[str, float] = {}

    def lap(self, stage: str) -> None:
        now = time.perf_counter()
        self._stages[f"{stage}_s"] = round(now - self._last, 3)
        self._last = now

    def report(self) -> None:
        elapsed = time.perf_counter() - self._started
        severity = (
            logging.WARNING
            if elapsed >= _SLOW_STORE_MUTATION_SECONDS
            else logging.DEBUG
        )
        if not logger.isEnabledFor(severity):
            return
        log_event(
            logger,
            INDEX_EVENT_NAMESPACE,
            "store_mutation_timed",
            severity=severity,
            thread=threading.current_thread().name,
            elapsed_s=round(elapsed, 3),
            fields=self._stages,
        )


class UnsettledStoreWriterError(RuntimeError):
    """The store writer thread settled no task within its bounded wait."""


class _ProgressDeadline:
    """A bound on how long a writer may go without settling a task.

    The backlog a shutdown waits on is several tasks deep, and each may hold
    a durable ledger transition as well as a store call. Bounding the whole
    drain fails a writer that is slow but still settling work, so the bound
    restarts every time a task settles and expires only on a stall.
    """

    __slots__ = ("_deadline", "_seen", "_timeout", "_writer")

    def __init__(self, writer: _SliceWriter, timeout: float) -> None:
        self._writer = writer
        self._timeout = timeout
        self._seen = writer.settled
        self._deadline = time.monotonic() + timeout

    def remaining(self) -> float:
        """Return the seconds left before the writer counts as stalled."""
        settled = self._writer.settled
        if settled != self._seen:
            self._seen = settled
            self._deadline = time.monotonic() + self._timeout
        return self._deadline - time.monotonic()


class _SliceWriter:
    """Single writer thread draining a bounded queue of store-write tasks.

    Overlaps slice N's storage I/O with slice N+1's encode while the calling
    (encoding) thread remains the only thread touching the GPU: the writer
    performs storage work exclusively and never acquires ``gpu_lock``. Tasks
    execute in submission order on one thread, so storage confirmations and
    checkpoints land in slice order. After the first task failure the writer
    stops writing and only releases the remaining tasks' vector fields; the
    recorded failure re-raises on the encoding side at the next ``submit`` or
    at ``close``. Every shutdown wait (the sentinel put and the join) is
    liveness-guarded and bounded by how long the writer may go without
    settling a task, so a wedged store call aborts the run rather than
    hanging it while a slow but progressing backlog still drains.
    """

    __slots__ = (
        "_discard_pending",
        "_failure",
        "_poll_seconds",
        "_queue",
        "_settled",
        "_settled_event",
        "_shutdown_timeout",
        "_submitted",
        "_thread",
    )

    def __init__(
        self,
        *,
        name: str,
        poll_seconds: float = _WRITER_POLL_SECONDS,
        shutdown_timeout_seconds: float = _WRITER_SHUTDOWN_TIMEOUT_S,
        task_scope: Callable[[], AbstractContextManager[None]] | None = None,
    ) -> None:
        import contextvars

        self._queue: queue.Queue[StoreWriteTask | None] = queue.Queue(
            maxsize=_WRITER_MAX_PENDING_SLICES
        )
        self._poll_seconds = poll_seconds
        self._shutdown_timeout = shutdown_timeout_seconds
        self._failure: BaseException | None = None
        self._settled = 0
        self._submitted = 0
        self._settled_event = threading.Event()
        self._discard_pending = threading.Event()
        # Daemon because both shutdown paths are bounded and both document
        # giving up: close raises once the bound expires and abandon logs and
        # returns, each leaving a thread that may still be parked or wedged in
        # a store call. A non-daemon thread makes that documented decision
        # unreachable - the interpreter then waits on the very thread the
        # bound exists to stop waiting for, and the process never exits.
        self._thread = threading.Thread(
            target=contextvars.copy_context().run,
            args=(self._run, task_scope),
            name=name,
            daemon=True,
        )
        self._thread.start()

    def _run(
        self, task_scope: Callable[[], AbstractContextManager[None]] | None
    ) -> None:
        try:
            with ExitStack() as scopes:
                self._drain(scopes, task_scope)
        except BaseException as exc:
            if self._failure is None:
                self._failure = exc
            self._settled_event.set()

    def _drain(
        self,
        scopes: ExitStack,
        task_scope: Callable[[], AbstractContextManager[None]] | None,
    ) -> None:
        while True:
            task = self._queue.get()
            if task is None:
                return
            try:
                if self._failure is None and not self._discard_pending.is_set():
                    if task_scope is not None:
                        scopes.enter_context(task_scope())
                        task_scope = None
                    if task.before_mutation is not None:
                        task.before_mutation()
                    execute_store_mutation(
                        task.write,
                        task.mutation_lifecycle,
                        after_acknowledgement=task.after_acknowledgement,
                    )
            except BaseException as exc:
                self._failure = exc
            finally:
                task.release()
                del task
                self._settled += 1
                self._settled_event.set()
            if self._discard_pending.is_set() and self._queue.empty():
                return

    @property
    def settled(self) -> int:
        """Return how many tasks the writer has settled so far."""
        return self._settled

    @property
    def failure(self) -> BaseException | None:
        """Return the first recorded write failure, if any."""
        return self._failure

    def _raise_if_failed(self) -> None:
        if self._failure is not None:
            raise self._failure

    def wait_for_encode_slot(self, *, run_control: RunControl) -> None:
        """Leave room for the next encode within two vector-bearing slices."""
        deadline = _ProgressDeadline(self, self._shutdown_timeout)
        while True:
            self._settled_event.clear()
            self._check_submission(run_control)
            if self._submitted - self._settled <= 1:
                return
            remaining = deadline.remaining()
            if remaining <= 0:
                raise UnsettledStoreWriterError(
                    "store writer did not free an encode slot"
                )
            self._settled_event.wait(timeout=min(self._poll_seconds, remaining))

    def _check_submission(self, run_control: RunControl) -> None:
        run_control.checkpoint()
        self._raise_if_failed()
        if not self._thread.is_alive():
            raise RuntimeError("store writer terminated unexpectedly")

    def submit(
        self,
        task: StoreWriteTask,
        *,
        run_control: RunControl = NO_RUN_CONTROL,
    ) -> None:
        """Queue one write task, re-raising any already-recorded failure.

        The caller retains cleanup responsibility for ``task`` until this
        method returns: on any raise here the task was not accepted and its
        ``release`` has not run.
        """
        while True:
            self._check_submission(run_control)
            try:
                self._queue.put(task, timeout=self._poll_seconds)
            except queue.Full:
                continue
            self._submitted += 1
            return

    def close(
        self,
        *,
        run_control: RunControl = NO_RUN_CONTROL,
        discard_pending_on_error: bool = False,
    ) -> None:
        """Drain outstanding writes and stop the writer, bounded end to end.

        Raises the writer's recorded failure once the thread settles, and
        raises :class:`UnsettledStoreWriterError` when the sentinel cannot be
        delivered or the thread does not terminate within the shutdown bound.

        Any exit that leaves the thread running abandons it here rather than
        propagating first. The checkpoint below raises on a cancel or a pause,
        and it does so before the sentinel is delivered, so the thread is left
        parked on an empty queue; a caller's error path cannot cover that,
        because the exception is raised *by* the shutdown it would run after.
        """
        try:
            self._drain_and_stop(run_control)
        except BaseException as exc:
            self.abandon(discard_pending=discard_pending_on_error)
            if (
                discard_pending_on_error
                and isinstance(exc, RunControlSignal)
                and self._failure is not None
                and not isinstance(self._failure, RunControlSignal)
            ):
                self._raise_if_failed()
            raise
        self._raise_if_failed()

    def _drain_and_stop(self, run_control: RunControl) -> None:
        """Deliver the sentinel and wait for the thread, both stall-bounded."""
        deadline = _ProgressDeadline(self, self._shutdown_timeout)
        sentinel_delivered = False
        while self._thread.is_alive() and not sentinel_delivered:
            run_control.checkpoint()
            if deadline.remaining() <= 0:
                break
            try:
                self._queue.put(None, timeout=self._poll_seconds)
            except queue.Full:
                continue
            sentinel_delivered = True
        while self._thread.is_alive():
            run_control.checkpoint()
            remaining = deadline.remaining()
            if remaining <= 0:
                break
            self._thread.join(timeout=min(self._poll_seconds, remaining))
        if self._thread.is_alive():
            logger.error(
                "store writer %r settled no task within %.0fs; aborting the run",
                self._thread.name,
                self._shutdown_timeout,
            )
            raise UnsettledStoreWriterError(
                f"store writer {self._thread.name!r} settled no task within "
                f"{self._shutdown_timeout:.0f}s"
            )

    def abandon(self, *, discard_pending: bool = False) -> None:
        """Best-effort stall-bounded shutdown for the encoding side's error path.

        A caller that discards queued mutations needs to know if a write is
        still in flight before it can reconcile partial storage.
        """
        if discard_pending:
            self._discard_pending.set()
        deadline = _ProgressDeadline(self, self._shutdown_timeout)
        while self._thread.is_alive():
            try:
                self._queue.put(None, timeout=self._poll_seconds)
                break
            except queue.Full:
                if deadline.remaining() <= 0:
                    break
        while self._thread.is_alive():
            remaining = deadline.remaining()
            if remaining <= 0:
                break
            self._thread.join(timeout=min(self._poll_seconds, remaining))
        if self._thread.is_alive():
            logger.error(
                "store writer %r still live after abandon; a store call may be wedged",
                self._thread.name,
            )
            if discard_pending:
                raise UnsettledStoreWriterError(
                    f"store writer {self._thread.name!r} did not stop after abandonment"
                )


@dataclass(frozen=True, slots=True)
class _VaultSliceRequest:
    """One bounded vault slice and its ordered publication controls."""

    slice_chunks: list[VaultChunk]
    slice_index: int
    model: EmbeddingModel
    store: VaultStore
    gpu_lock: threading.Lock | None
    sparse_enabled: bool
    probe: MemoryProbe
    ingest_wait: bool = True
    run_control: RunControl = NO_RUN_CONTROL
    reuse: DonorReuseContext | None = None
    writer: _SliceWriter | None = None
    release_cache: bool = True
    before_forward: Callable[[str], None] | None = None
    after_forward: Callable[[str], None] | None = None
    on_encode_bucket: Callable[[str, EncodeBucketProgress], None] | None = None
    mutation_lifecycle: StoreMutationLifecycle | None = None
    after_acknowledgement: Callable[[], None] | None = None
    write_policy: StoreWritePolicy | None = None


def _encode_and_upsert_vault_slice(request: _VaultSliceRequest) -> None:
    """Encode one vault chunk slice and store it, inline or via the writer.

    ``ingest_wait=False`` defers the server-mode apply handshake to the
    caller's ingest barrier; the embedded backend ignores it.
    ``release_cache=False`` skips this slice's CUDA cache flush so the
    caller's cadence throttle decides when the allocator is emptied.

    With a ``writer``, the synchronous upsert is handed to the single writer
    thread so the next slice's encode overlaps this slice's storage I/O; the
    writer releases the slice's vector fields once its upsert settles. The
    per-slice CUDA cache flush stays on this (encoding) thread at the same
    once-per-slice cadence as the inline path.
    """

    def _after_encode() -> None:
        request.probe.checkpoint(f"slice-{request.slice_index}-after-encode")

    request.probe.checkpoint(f"slice-{request.slice_index}-before-encode")
    handed_off = False
    try:
        request.run_control.checkpoint()
        _encode_slice_vector_fields(
            _VectorEncodeRequest(
                chunks=request.slice_chunks,
                slice_texts=[vault_embed_text(chunk) for chunk in request.slice_chunks],
                model=request.model,
                gpu_lock=request.gpu_lock,
                sparse_enabled=request.sparse_enabled,
                encode_batch_size=None,
                after_encode=_after_encode,
                before_forward=request.before_forward,
                after_forward=request.after_forward,
                on_encode_bucket=request.on_encode_bucket,
                reuse=request.reuse,
            )
        )
        request.run_control.checkpoint()
        if request.writer is None:
            execute_store_mutation(
                partial(
                    request.store.upsert_document_chunks,
                    request.slice_chunks,
                    write_policy=request.write_policy,
                    wait=request.ingest_wait,
                ),
                request.mutation_lifecycle,
                after_acknowledgement=request.after_acknowledgement,
            )
        else:
            request.writer.submit(
                StoreWriteTask(
                    write=partial(
                        request.store.upsert_document_chunks,
                        request.slice_chunks,
                        write_policy=request.write_policy,
                        wait=request.ingest_wait,
                    ),
                    release=partial(_release_vector_fields, request.slice_chunks),
                    mutation_lifecycle=request.mutation_lifecycle,
                    after_acknowledgement=request.after_acknowledgement,
                ),
                run_control=request.run_control,
            )
            handed_off = True
    finally:
        if not handed_off:
            _release_vector_fields(request.slice_chunks)
        if request.release_cache:
            _release_cuda_cache()


def report_forward_entry(
    reporter: ProgressReporter,
    ordinal: int,
    items: int,
    kind: str,
) -> None:
    """Adapt one slice's forward-entry boundary onto the progress reporter."""
    del kind
    reporter.forward_started(ordinal=ordinal, items=items)


def report_forward_exit(
    reporter: ProgressReporter,
    ordinal: int,
    items: int,
    kind: str,
) -> None:
    """Adapt one slice's forward-exit boundary onto the progress reporter."""
    del kind
    reporter.forward_finished(ordinal=ordinal, items=items)


@runtime_checkable
class _EncodeTelemetrySink(Protocol):
    """The encode-state surface a progress reporter may also publish.

    Forward boundaries mean something to every reporter; encode budget and
    memory-retry state only mean something to one with a job record behind
    it. Narrowing to the capability keeps that state off the reporters that
    have nowhere to put it, without a no-op member on each of them.
    """

    def encode_bucket_observed(
        self,
        *,
        token_budget: int | None,
        bucket_items: int | None,
        items_done: int | None,
        items_total: int | None,
    ) -> None: ...

    def encode_oom(self) -> None: ...


class EncodeBucketReporter:
    """Adapt one slice's per-bucket encode boundaries onto the reporter.

    The encoder splits a slice into token-budgeted buckets and calls this at
    each boundary, on the encoding thread and outside any GPU-lock hold. Every
    boundary reopens or closes the forward window, so a slice that takes
    minutes reads as work moving through it instead of one silent open
    window, and every boundary republishes the token budget and bucket size
    the encoder is working under, which is what makes a collapsed encode rate
    attributable to a memory ceiling rather than to a stuck pass.

    The window is always reported with the slice's own item count, which is
    what that number has to mean for a reader who finds the window open:
    the sub-slice climb through those items is published beside the budget
    instead, as a done-and-total pair that says what it is without a second
    field to read it against.

    Bucket progress carries the encoder's running memory-retry count rather
    than an event per retry, so each rise in it is republished as the retries
    it stands for. The dense and sparse encodes of one slice share this
    adapter but hold independent counts that each restart at zero, so the
    drained total is tracked per encode kind - a sparse retry is never read
    as already reported because a dense count got there first.
    """

    __slots__ = ("_items", "_ooms_reported", "_ordinal", "_reporter", "_sink")

    def __init__(
        self,
        reporter: ProgressReporter,
        ordinal: int,
        items: int,
    ) -> None:
        self._reporter = reporter
        self._ordinal = ordinal
        self._items = items
        self._sink = reporter if isinstance(reporter, _EncodeTelemetrySink) else None
        self._ooms_reported: dict[str, int] = {}

    def __call__(self, phase: str, progress: EncodeBucketProgress) -> None:
        try:
            self._publish(phase, progress)
        except Exception:
            # This runs inside the encoder's bucket loop, so raising would
            # discard every bucket the slice has already encoded. Reporting is
            # never worth an encode: record the failure and let the slice run.
            logger.warning("encode bucket telemetry failed", exc_info=True)

    def _publish(self, phase: str, progress: EncodeBucketProgress) -> None:
        if self._sink is not None:
            reported = self._ooms_reported.get(progress.kind, 0)
            while reported < progress.oom_count:
                reported += 1
                self._sink.encode_oom()
            self._ooms_reported[progress.kind] = reported
            self._sink.encode_bucket_observed(
                token_budget=progress.token_budget,
                bucket_items=progress.bucket_items,
                items_done=progress.items_done,
                items_total=progress.items_total,
            )
        if phase == "before":
            self._reporter.forward_started(
                ordinal=self._ordinal,
                items=self._items,
            )
            return
        self._reporter.forward_finished(
            ordinal=self._ordinal,
            items=self._items,
        )


def _stream_encode_and_upsert_vault(request: VaultStreamRequest) -> dict[str, int]:
    """Encode dense + sparse vectors and upsert per-slice.

    Streaming the pipeline slice-by-slice keeps peak memory bounded to
    one batch's worth of embedding tensors and attention activations.
    The caching allocator is flushed at each slice boundary.

    Chunks are processed in length-sorted order (longest first) so each
    slice contains length-uniform texts. Combined with
    SentenceTransformer's per-call length sort and the smaller
    ``embedding_encode_batch_size`` sub-batching, this eliminates the
    padding-waste pathology described in #68 where a single 8000-char
    research doc would force a 64-doc slice's attention matrix to be
    padded for everyone. The Qdrant upsert is order-independent
    (idempotent by chunk point key) so the input order is purely a perf
    optimisation. Wall-clock work, #68.

    Returns:
        Mapping of document id to the number of chunks written for it,
        so callers can purge stale tail chunks of documents that
        shrank since the previous run.
    """
    from ..config._settings import get_config
    from ..memory_probe import MemoryProbe
    from ._vault_prep import split_documents

    cfg = get_config()
    sparse_enabled = cfg.sparse_enabled
    chunk_chars = int(cfg.vault_chunk_chars)
    run_control = (
        request.checkpoint.run_policy
        if request.checkpoint is not None
        else request.run_control
    )
    write_policy = (
        request.checkpoint.run_policy.store_write_policy
        if request.checkpoint is not None
        else None
    )
    run_control.checkpoint()

    # Expand documents into heading-aware chunks (one point each), then
    # sort by embed-text length, longest first. SentenceTransformer
    # sorts again per call, but the slice-level sort makes each slice's
    # longest text close in length to its shortest, bounding the
    # slice's worst-case padding cost.
    chunks = split_documents(request.docs, chunk_chars, run_control=run_control)
    chunk_counts = {c.doc_id: c.chunk_count for c in chunks}
    if request.checkpoint is not None:
        chunks = request.checkpoint.pending_chunks(
            chunks, request.content_identities or {}
        )
    sorted_chunks = sorted(chunks, key=lambda c: -len(vault_embed_text(c)))

    # Same fail-fast contract as the codebase path: refuse a run the
    # store volume cannot absorb before any encoding starts.
    request.store.disk_headroom_preflight(len(sorted_chunks))

    with MemoryProbe(name="vault-full-index") as probe:
        request.reporter.phase_start("embed + upsert documents", len(sorted_chunks))
        writer = _SliceWriter(name="vault-slice-writer")
        try:
            try:
                flush_slices = max(1, int(cfg.vault_cache_flush_slices))
                for slice_index, i in enumerate(
                    range(0, len(sorted_chunks), request.slice_size)
                ):
                    run_control.checkpoint()
                    slice_chunks = sorted_chunks[i : i + request.slice_size]
                    is_last = i + request.slice_size >= len(sorted_chunks)
                    lifecycle = (
                        request.checkpoint.chunk_lifecycle(
                            slice_chunks,
                            request.content_identities or {},
                        )
                        if request.checkpoint is not None
                        else None
                    )
                    after_acknowledgement = (
                        partial(
                            request.checkpoint.record_confirmed_chunks,
                            slice_chunks,
                            request.content_identities or {},
                        )
                        if request.checkpoint is not None
                        else None
                    )
                    _encode_and_upsert_vault_slice(
                        _VaultSliceRequest(
                            slice_chunks=slice_chunks,
                            slice_index=i,
                            model=request.model,
                            store=request.store,
                            gpu_lock=request.gpu_lock,
                            sparse_enabled=sparse_enabled,
                            probe=probe,
                            ingest_wait=request.ingest_wait,
                            run_control=run_control,
                            reuse=request.reuse,
                            writer=writer,
                            release_cache=(
                                is_last or (slice_index + 1) % flush_slices == 0
                            ),
                            before_forward=partial(
                                report_forward_entry,
                                request.reporter,
                                slice_index,
                                len(slice_chunks),
                            ),
                            after_forward=partial(
                                report_forward_exit,
                                request.reporter,
                                slice_index,
                                len(slice_chunks),
                            ),
                            on_encode_bucket=EncodeBucketReporter(
                                request.reporter,
                                slice_index,
                                len(slice_chunks),
                            ),
                            mutation_lifecycle=lifecycle,
                            after_acknowledgement=after_acknowledgement,
                            write_policy=write_policy,
                        )
                    )
                    probe.checkpoint(f"slice-{i}-after-empty-cache")
                    request.reporter.advance(len(slice_chunks))
            except BaseException:
                writer.abandon()
                raise
            writer.close(run_control=run_control)
        finally:
            # Always close the phase so progress reporters never see
            # an unbalanced phase_start/phase_end pair, even when the
            # slice loop raises (CUDA OOM, Qdrant I/O error, etc).
            request.reporter.phase_end()

    if probe.samples:
        logger.info("%s", probe.report())
    return chunk_counts


#: What separates the locational parts of an embedding input from each
#: other, and the whole header from the content. Both builders composed
#: this by hand with the same two literals. They are not decoration: the
#: header is what lets a query match a chunk through its location rather
#: than only its body, so code and document inputs drifting apart in format
#: makes their scores quietly less comparable, and nothing fails.


def encode_and_upsert_document_slice(request: DocumentSliceRequest) -> None:
    """Encode and publish one bounded document-only slice.

    Without a ``writer`` the upsert and its confirmation callback run
    synchronously on this thread. With a ``writer``, both are handed to the
    single writer thread in submission order, so the next slice's encode
    overlaps this slice's storage I/O; the writer releases the slice's vector
    fields once the task settles, and any write failure re-raises on the
    encoding side at the next hand-off or at the writer's close.
    """
    from ..config._settings import get_config

    if not request.chunks:
        return
    if (
        request.mutation_lifecycle is not None
        and not request.mutation_lifecycle.confirm_when_stored
    ):
        raise ValueError(
            "document slice mutations are synchronous and must confirm after "
            "acknowledgement"
        )
    handed_off = False
    try:
        request.run_control.checkpoint()
        _encode_slice_vector_fields(
            _VectorEncodeRequest(
                chunks=request.chunks,
                slice_texts=[document_embed_text(chunk) for chunk in request.chunks],
                model=request.model,
                gpu_lock=request.gpu_lock,
                sparse_enabled=bool(get_config().sparse_enabled),
                encode_batch_size=request.encode_batch_size,
                after_forward=request.after_forward,
                on_cuda_oom=request.on_cuda_oom,
                reuse=request.reuse,
            )
        )
        request.run_control.checkpoint()
        if request.writer is None:
            execute_store_mutation(
                partial(
                    request.store.upsert_document_content_chunks,
                    request.chunks,
                    write_policy=request.write_policy,
                ),
                request.mutation_lifecycle,
                after_acknowledgement=request.on_storage_confirmed,
            )
        else:
            request.writer.submit(
                StoreWriteTask(
                    write=partial(
                        _write_document_slice,
                        request.chunks,
                        store=request.store,
                        write_policy=request.write_policy,
                    ),
                    release=partial(_release_vector_fields, request.chunks),
                    mutation_lifecycle=request.mutation_lifecycle,
                    after_acknowledgement=request.on_storage_confirmed,
                ),
                run_control=request.run_control,
            )
            handed_off = True
    finally:
        if not handed_off:
            _release_vector_fields(request.chunks)
        if request.release_cache:
            _release_cuda_cache()


def _write_document_slice(
    slice_chunks: list[DocumentChunk],
    *,
    store: VaultStore,
    write_policy: StoreWritePolicy | None,
) -> None:
    """Publish one encoded document slice in writer order."""
    store.upsert_document_content_chunks(
        slice_chunks,
        write_policy=write_policy,
    )


def encode_and_upsert_code_slice(
    request: CodeSliceRequest, writer: _SliceWriter
) -> None:
    """Encode one code slice and transfer its CPU vectors to the ordered writer."""
    from ..config._settings import get_config

    cfg = get_config()

    if not request.chunks:
        return
    if (
        request.mutation_lifecycle is not None
        and request.mutation_lifecycle.confirm_when_stored is not request.ingest_wait
    ):
        raise ValueError(
            "code slice mutation confirmation must match its ingest_wait barrier"
        )
    handed_off = False
    try:
        request.run_control.checkpoint()
        _encode_slice_vector_fields(
            _VectorEncodeRequest(
                chunks=request.chunks,
                slice_texts=[code_embed_text(chunk) for chunk in request.chunks],
                model=request.model,
                gpu_lock=request.gpu_lock,
                sparse_enabled=bool(cfg.sparse_enabled),
                encode_batch_size=request.encode_batch_size,
                before_forward=request.before_forward,
                after_forward=request.after_forward,
                on_encode_bucket=request.on_encode_bucket,
                on_cuda_oom=request.on_cuda_oom,
                reuse=request.reuse,
            )
        )
        request.run_control.checkpoint()
        writer.submit(
            StoreWriteTask(
                write=partial(
                    request.store.upsert_code_chunks,
                    request.chunks,
                    write_policy=request.write_policy,
                    wait=request.ingest_wait,
                ),
                release=partial(_release_vector_fields, request.chunks),
                mutation_lifecycle=request.mutation_lifecycle,
                after_acknowledgement=request.on_storage_confirmed,
                before_mutation=request.run_control.checkpoint,
            ),
            run_control=request.run_control,
        )
        handed_off = True
    finally:
        if not handed_off:
            _release_vector_fields(request.chunks)
        if request.release_cache:
            _release_cuda_cache()
