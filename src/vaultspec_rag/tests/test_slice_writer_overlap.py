"""Real-object coverage for the writer-side encode/upsert overlap pipeline.

These tests drive the real vault streaming path against a real local Qdrant
store in a temp dir, with latency injected by subclassing the store's own
upsert (no mocks of the pipeline under test). The encoder is a minimal
deterministic object satisfying the same structural protocol the production
model exposes, so thread ownership and overlap are observable without a GPU.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

import pytest

from .._store_models import (
    CodeChunk,
    DocumentChunk,
    DocumentPayload,
    VaultChunk,
    VaultDocument,
)

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from .._store_writes import StoreWritePolicy
    from ..embeddings import EmbeddingModel
    from ..job_control import RunControl
from ..indexer._streaming import (
    StoreWriteTask,
    UnsettledStoreWriterError,
    _release_cuda_cache,
    _SliceWriter,
    _stream_encode_and_upsert_vault,
    encode_and_upsert_code_slice,
    encode_and_upsert_document_slice,
    execute_store_mutation,
)
from ..indexer._streaming_types import (
    CodeSliceRequest,
    DocumentSliceRequest,
    StoreMutationLifecycle,
    VaultStreamRequest,
)
from ..job_control import CancelRequested
from ..progress import NullProgressReporter
from ..store_runtime import VaultStore

_DIM = 8


def _record_prepare(events: list[str], *, should_apply: bool = True) -> bool:
    events.append("prepare")
    return should_apply


@dataclass(slots=True)
class _SparseRow:
    indices: list[int] = field(default_factory=lambda: [0])
    values: list[float] = field(default_factory=lambda: [1.0])


class _RecordingEncoder:
    """Deterministic encoder recording per-call spans and thread identity."""

    device = "cpu"

    def __init__(self, *, encode_seconds: float = 0.0) -> None:
        self._encode_seconds = encode_seconds
        self.encode_spans: list[tuple[float, float]] = []
        self.encode_threads: list[int] = []
        self.encoded_slices: list[list[str]] = []
        self.seen_batch_sizes: list[int | None] = []
        self.seen_gpu_locks: list[threading.Lock | None] = []

    def encode_documents_on_device(
        self,
        texts: list[str],
        batch_size: int | None = None,
        gpu_lock: threading.Lock | None = None,
        on_bucket: object | None = None,
    ) -> list[list[float]]:
        del on_bucket
        started = time.monotonic()
        self.seen_batch_sizes.append(batch_size)
        self.seen_gpu_locks.append(gpu_lock)
        self.encode_threads.append(threading.get_ident())
        self.encoded_slices.append(list(texts))
        if self._encode_seconds:
            time.sleep(self._encode_seconds)
        rows = [[float(len(text) % 7) + 0.25] * _DIM for text in texts]
        self.encode_spans.append((started, time.monotonic()))
        return rows

    def encode_documents_sparse(
        self,
        texts: list[str],
        batch_size: int | None = None,
        gpu_lock: threading.Lock | None = None,
        on_bucket: object | None = None,
    ) -> list[_SparseRow]:
        del on_bucket
        self.seen_batch_sizes.append(batch_size)
        self.seen_gpu_locks.append(gpu_lock)
        return [_SparseRow() for _ in texts]


class _SlowUpsertStore(VaultStore):
    """Real local store whose vault upsert carries injected latency."""

    def __init__(self, root: Path, *, latency_seconds: float) -> None:
        super().__init__(root, embedding_dim=_DIM)
        self._latency_seconds = latency_seconds
        self.upsert_windows: list[tuple[float, float]] = []
        self.upsert_threads: list[int] = []
        self.upserted_slices: list[list[str]] = []

    def upsert_document_chunks(
        self,
        chunks: list[VaultChunk],
        *,
        write_policy: StoreWritePolicy | None,
        wait: bool = True,
    ) -> None:
        started = time.monotonic()
        self.upsert_threads.append(threading.get_ident())
        time.sleep(self._latency_seconds)
        super().upsert_document_chunks(chunks, write_policy=write_policy, wait=wait)
        self.upsert_windows.append((started, time.monotonic()))
        self.upserted_slices.append(
            [f"{chunk.doc_id}#c{chunk.ordinal}" for chunk in chunks]
        )


class _FailingUpsertStore(VaultStore):
    """Real local store whose vault upsert fails on the second slice."""

    def __init__(self, root: Path) -> None:
        super().__init__(root, embedding_dim=_DIM)
        self.upsert_calls = 0

    def upsert_document_chunks(
        self,
        chunks: list[VaultChunk],
        *,
        write_policy: StoreWritePolicy | None,
        wait: bool = True,
    ) -> None:
        self.upsert_calls += 1
        if self.upsert_calls == 2:
            raise RuntimeError("injected upsert failure")
        super().upsert_document_chunks(chunks, write_policy=write_policy, wait=wait)


def _doc(index: int) -> VaultDocument:
    return VaultDocument(
        id=f"research/doc-{index:02d}",
        path=f"research/doc-{index:02d}.md",
        doc_type="research",
        feature="feature-x",
        date="2026-01-01",
        tags=["#research", "#feature-x"],
        related=[],
        title=f"Doc {index}",
        status="",
        content=f"short body {index} " + ("x" * (10 + index)),
        vector=[],
    )


def _stream(
    store: VaultStore,
    encoder: _RecordingEncoder,
    *,
    n_docs: int = 6,
    slice_size: int = 2,
) -> dict[str, int]:
    # The encoder satisfies the streaming path's structural encode protocol;
    # the cast keeps the real GPU model out of a threading/timing test.
    return _stream_encode_and_upsert_vault(
        VaultStreamRequest(
            docs=[_doc(index) for index in range(n_docs)],
            slice_size=slice_size,
            model=cast("EmbeddingModel", encoder),
            store=store,
            gpu_lock=threading.Lock(),
            reporter=NullProgressReporter(),
        )
    )


class TestVaultEncodeUpsertOverlap:
    """The vault path must overlap slice N's upsert with slice N+1's encode."""

    @pytest.mark.unit
    def test_next_slice_encode_starts_while_prior_upsert_is_in_flight(
        self,
        tmp_path: Path,
    ) -> None:
        # Latency injection: upserts are slow enough that, with overlap, at
        # least one later encode must begin inside an earlier upsert's
        # in-flight window. A mutation that moves the upsert back inline on
        # the encoding thread serializes the two and turns this red.
        # Warm the lazy torch import behind the per-slice cache flush first,
        # so its one-off cost cannot serialize the timed windows.
        _release_cuda_cache()
        with _SlowUpsertStore(tmp_path, latency_seconds=0.4) as store:
            encoder = _RecordingEncoder(encode_seconds=0.05)
            counts = _stream(store, encoder)
            assert len(store.upsert_windows) == 3
            overlapped = any(
                upsert_start <= encode_start < upsert_end
                for encode_start, _encode_end in encoder.encode_spans[1:]
                for upsert_start, upsert_end in store.upsert_windows
            )
            assert overlapped, "no encode started while an upsert was in flight"
            assert set(counts.values()) == {1}

    @pytest.mark.unit
    def test_exactly_one_writer_thread_and_encode_stays_on_the_caller(
        self,
        tmp_path: Path,
    ) -> None:
        with _SlowUpsertStore(tmp_path, latency_seconds=0.05) as store:
            encoder = _RecordingEncoder()
            caller = threading.get_ident()
            _stream(store, encoder)
            # One writer thread only: a mutation adding a second writer (or any
            # second storage consumer) makes this set grow past one.
            assert len(set(store.upsert_threads)) == 1
            # Upserts moved off the encoding thread: a mutation that calls the
            # store inline on the encoding thread turns this assertion red.
            assert store.upsert_threads[0] != caller
            # The caller stays the only encode (GPU-consumer) thread.
            assert set(encoder.encode_threads) == {caller}

    @pytest.mark.unit
    def test_slices_are_stored_in_encode_order(self, tmp_path: Path) -> None:
        with _SlowUpsertStore(tmp_path, latency_seconds=0.05) as store:
            encoder = _RecordingEncoder()
            _stream(store, encoder)

            # The single FIFO writer preserves the encode-submission order, so
            # storage confirmations land in exact slice order. Each embed text is
            # "Doc {n}\n\n{body}", mapping back to the doc id that was upserted.
            def _expected_ids(texts: list[str]) -> list[str]:
                return [
                    f"research/doc-{int(text.splitlines()[0].split()[1]):02d}#c0"
                    for text in texts
                ]

            assert store.upserted_slices == [
                _expected_ids(texts) for texts in encoder.encoded_slices
            ]

    @pytest.mark.unit
    def test_a_writer_failure_fails_the_run(self, tmp_path: Path) -> None:
        with _FailingUpsertStore(tmp_path) as store:
            encoder = _RecordingEncoder()
            # The failure surfaces on the encoding side, so callers never reach
            # their stale-purge or metadata-publish steps. A mutation that stops
            # recording the writer's failure turns this into a silent success.
            with pytest.raises(RuntimeError, match="injected upsert failure"):
                _stream(store, encoder)


class TestSliceWriterContract:
    """Direct coverage of the writer thread's ordering and shutdown bounds."""

    @pytest.mark.unit
    def test_writer_keeps_one_task_scope_on_its_thread(self) -> None:
        events: list[tuple[str, int]] = []
        producer = threading.get_ident()

        @contextmanager
        def scope() -> Generator[None]:
            events.append(("enter", threading.get_ident()))
            try:
                yield
            finally:
                events.append(("exit", threading.get_ident()))

        def write() -> None:
            events.append(("write", threading.get_ident()))

        writer = _SliceWriter(name="scoped-writer", task_scope=scope)
        writer.submit(StoreWriteTask(write=write, release=lambda: None))
        writer.submit(StoreWriteTask(write=write, release=lambda: None))
        writer.close()
        assert [event for event, _ in events] == ["enter", "write", "write", "exit"]
        threads = {thread for _, thread in events}
        assert len(threads) == 1 and producer not in threads

    @pytest.mark.unit
    def test_tasks_run_in_submission_order_on_one_thread(self) -> None:
        writer = _SliceWriter(name="order-writer")
        executed: list[int] = []
        threads: list[int] = []

        def _work(index: int) -> None:
            threads.append(threading.get_ident())
            time.sleep(0.01 if index % 2 else 0.03)
            executed.append(index)

        for index in range(6):
            writer.submit(
                StoreWriteTask(
                    write=lambda index=index: _work(index),
                    release=lambda: None,
                )
            )
        writer.close()
        assert executed == list(range(6))
        assert len(set(threads)) == 1

    @pytest.mark.unit
    def test_mutation_intent_precedes_store_and_confirmation_precedes_release(
        self,
    ) -> None:
        """Mutation: moving prepare after the store call makes this guard red."""
        events: list[str] = []
        lifecycle = StoreMutationLifecycle(
            prepare=lambda: _record_prepare(events),
            mark_applied=lambda: events.append("applied"),
            confirm=lambda: events.append("confirmed"),
            confirm_when_stored=True,
        )
        writer = _SliceWriter(name="receipt-order-writer")
        writer.submit(
            StoreWriteTask(
                write=lambda: events.extend(("store-enter", "store-return")),
                release=lambda: events.append("release"),
                mutation_lifecycle=lifecycle,
            )
        )
        writer.close()

        assert events == [
            "prepare",
            "store-enter",
            "store-return",
            "applied",
            "confirmed",
            "release",
        ]

    @pytest.mark.unit
    def test_store_failure_leaves_only_prepared_mutation_intent(self) -> None:
        """Mutation: marking APPLIED in a finally block makes this guard red."""
        events: list[str] = []
        lifecycle = StoreMutationLifecycle(
            prepare=lambda: _record_prepare(events),
            mark_applied=lambda: events.append("applied"),
            confirm=lambda: events.append("confirmed"),
            confirm_when_stored=True,
        )

        def _fail() -> None:
            events.append("store")
            raise RuntimeError("injected mutation failure")

        with pytest.raises(RuntimeError, match="injected mutation failure"):
            execute_store_mutation(_fail, lifecycle)
        assert events == ["prepare", "store"]

    @pytest.mark.unit
    def test_async_acknowledgement_stays_applied_until_owning_barrier(self) -> None:
        """Mutation: confirming every acknowledged write makes this guard red."""
        events: list[str] = []
        lifecycle = StoreMutationLifecycle(
            prepare=lambda: _record_prepare(events),
            mark_applied=lambda: events.append("applied"),
            confirm=lambda: events.append("confirmed"),
            confirm_when_stored=False,
        )

        execute_store_mutation(lambda: events.append("store"), lifecycle)
        assert events == ["prepare", "store", "applied"]

        lifecycle.confirm()
        assert events == ["prepare", "store", "applied", "confirmed"]

    @pytest.mark.unit
    def test_confirmed_exact_replay_skips_the_store_but_not_the_record(self) -> None:
        """The store call is skipped; the checkpoint record still happens.

        Both halves are the assertion. No ``store`` event proves the bytes are
        not written twice, which is the cost this path exists to avoid. The
        ``acknowledged`` event proves the unit is still recorded, because the
        state that reaches here is the one where it may not be: a mutation an
        earlier attempt applied and died before confirming. The file state the
        published proof is built from is written by that callback alone, so a
        guard that demanded silence here would be pinning a breadth shortfall
        in place.

        Mutation: returning before the acknowledgement fails this on the
        record assertion. This test is the only runnable coverage of that
        branch - the whole unit lane stays green under the same mutation - so
        loosening it removes the last thing watching the applied-but-
        unconfirmed window.
        """
        events: list[str] = []
        lifecycle = StoreMutationLifecycle(
            prepare=lambda: _record_prepare(events, should_apply=False),
            mark_applied=lambda: events.append("applied"),
            confirm=lambda: events.append("confirmed"),
            confirm_when_stored=False,
        )

        execute_store_mutation(
            lambda: events.append("store"),
            lifecycle,
            after_acknowledgement=lambda: events.append("acknowledged"),
        )

        assert "store" not in events
        assert events == ["prepare", "acknowledged"]

    @pytest.mark.unit
    def test_code_and_document_slices_drive_lifecycle_and_code_barrier(
        self,
        tmp_path: Path,
    ) -> None:
        """Mutation: bypassing either real slice lifecycle makes this red."""
        with VaultStore(tmp_path / "store", embedding_dim=_DIM) as store:
            encoder = cast("EmbeddingModel", _RecordingEncoder())
            code_events: list[str] = []
            code_lifecycle = StoreMutationLifecycle(
                prepare=lambda: _record_prepare(code_events),
                mark_applied=lambda: code_events.append("applied"),
                confirm=lambda: code_events.append("confirmed"),
                confirm_when_stored=False,
            )
            code_writer = _SliceWriter(name="code-receipt-writer")
            encode_and_upsert_code_slice(
                CodeSliceRequest(
                    chunks=[
                        CodeChunk(
                            id="src/a.py:1-1",
                            path="src/a.py",
                            language="python",
                            content="value = 1",
                            line_start=1,
                            line_end=1,
                        )
                    ],
                    model=encoder,
                    store=store,
                    gpu_lock=None,
                    ingest_wait=False,
                    mutation_lifecycle=code_lifecycle,
                ),
                code_writer,
            )
            code_writer.close()
            assert code_events == ["prepare", "applied"]
            store.apply_ingest_barrier(store.CODE_TABLE_NAME, expected_points=1)
            code_lifecycle.confirm()
            assert code_events == ["prepare", "applied", "confirmed"]

            document_events: list[str] = []
            document_lifecycle = StoreMutationLifecycle(
                prepare=lambda: _record_prepare(document_events),
                mark_applied=lambda: document_events.append("applied"),
                confirm=lambda: document_events.append("confirmed"),
                confirm_when_stored=True,
            )
            encode_and_upsert_document_slice(
                DocumentSliceRequest(
                    chunks=[
                        DocumentChunk(
                            id="docs/a.txt#0",
                            payload=DocumentPayload(
                                source_path="docs/a.txt",
                                unit_ordinal=0,
                                content_fingerprint="content-v1",
                                content="document body",
                            ),
                        )
                    ],
                    model=encoder,
                    store=store,
                    gpu_lock=None,
                    mutation_lifecycle=document_lifecycle,
                )
            )
            assert document_events == ["prepare", "applied", "confirmed"]

    @pytest.mark.unit
    def test_cancellation_during_prepare_never_touches_storage(self) -> None:
        """Mutation: moving preparation after storage makes this guard red."""
        store_calls = 0

        def cancel_prepare() -> bool:
            raise CancelRequested

        def write() -> None:
            nonlocal store_calls
            store_calls += 1

        lifecycle = StoreMutationLifecycle(
            prepare=cancel_prepare,
            mark_applied=lambda: None,
            confirm=lambda: None,
            confirm_when_stored=True,
        )
        with pytest.raises(CancelRequested):
            execute_store_mutation(write, lifecycle)
        assert store_calls == 0

    @pytest.mark.unit
    def test_a_cancel_during_close_leaves_no_live_writer_thread(self) -> None:
        """A shutdown interrupted by its own checkpoint must still stop.

        ``close`` checkpoints the run control before delivering the sentinel,
        so a cancel raises out of the shutdown itself. The caller's error path
        cannot cover that - it would have run *before* the close it is
        unwinding - so the writer has to abandon the thread on its way out.
        Left undone, the thread parks on an empty queue forever and, being
        non-daemon, takes interpreter exit with it: the process finishes every
        unit of work and then hangs, which reads as a slow run rather than a
        defect.

        Mutation proof: dropping the ``except BaseException: self.abandon()``
        wrapper from ``close`` fails this on the ``is_alive()`` assertion
        below, not on the ``raises``.
        """

        class _CancelOnCheckpoint:
            def checkpoint(self) -> None:
                raise CancelRequested

        writer = _SliceWriter(name="cancel-during-close-writer")
        with pytest.raises(CancelRequested):
            writer.close(run_control=cast("RunControl", _CancelOnCheckpoint()))

        writer._thread.join(timeout=5.0)
        assert not writer._thread.is_alive(), (
            "writer thread outlived a cancelled close; it would block "
            "interpreter shutdown for the life of the process"
        )

    @pytest.mark.unit
    def test_the_writer_thread_never_blocks_interpreter_exit(self) -> None:
        """The thread is a daemon, so an abandoned writer cannot wedge exit.

        Both shutdown paths are bounded and both document giving up on a
        thread they could not settle. That decision is only reachable if the
        interpreter is not itself waiting on the thread.
        """
        writer = _SliceWriter(name="daemon-contract-writer")
        try:
            assert writer._thread.daemon is True
        finally:
            writer.close()

    @pytest.mark.unit
    def test_failure_releases_later_tasks_without_writing_them(self) -> None:
        writer = _SliceWriter(name="failing-writer")
        written: list[int] = []
        released: list[int] = []

        def _fail() -> None:
            raise RuntimeError("injected write failure")

        writer.submit(StoreWriteTask(write=_fail, release=lambda: released.append(0)))
        writer.submit(
            StoreWriteTask(
                write=lambda: written.append(1),
                release=lambda: released.append(1),
            )
        )
        with pytest.raises(RuntimeError, match="injected write failure"):
            writer.close()
        # After the first failure the writer only releases queued work; the
        # forbidden thing this guards is a later slice being published on top
        # of a failed earlier one.
        assert written == []
        assert released == [0, 1]

    @pytest.mark.unit
    def test_submit_after_failure_reraises_and_leaves_the_task_unwritten(
        self,
    ) -> None:
        writer = _SliceWriter(name="post-failure-writer")

        def _fail() -> None:
            raise RuntimeError("injected write failure")

        writer.submit(StoreWriteTask(write=_fail, release=lambda: None))
        deadline = time.monotonic() + 5.0
        while writer.failure is None and time.monotonic() < deadline:
            time.sleep(0.01)
        with pytest.raises(RuntimeError, match="injected write failure"):
            writer.submit(StoreWriteTask(write=lambda: None, release=lambda: None))
        with pytest.raises(RuntimeError, match="injected write failure"):
            writer.close()

    @pytest.mark.unit
    def test_wedged_writer_close_raises_within_its_bound(self) -> None:
        # Wedge safety: close() must log-and-raise within its shutdown bound
        # rather than wait forever on a stuck store call. The helper thread's
        # bounded join is this test's own timeout guard - a mutation removing
        # the shutdown deadline makes close() hang and turns the liveness
        # assertion red instead of hanging the suite.
        writer = _SliceWriter(
            name="wedged-writer",
            shutdown_timeout_seconds=0.5,
        )
        unwedge = threading.Event()

        def _wedged_write() -> None:
            unwedge.wait(20.0)

        writer.submit(StoreWriteTask(write=_wedged_write, release=lambda: None))
        outcome: dict[str, BaseException] = {}

        def _close() -> None:
            try:
                writer.close()
            except BaseException as exc:
                outcome["raised"] = exc

        closer = threading.Thread(target=_close, name="wedge-closer")
        started = time.monotonic()
        closer.start()
        closer.join(timeout=10.0)
        try:
            assert not closer.is_alive(), "close() hung past its shutdown bound"
            assert isinstance(outcome.get("raised"), UnsettledStoreWriterError)
            assert time.monotonic() - started < 10.0
        finally:
            unwedge.set()
            closer.join(timeout=10.0)


@pytest.mark.unit
def test_a_slow_but_progressing_backlog_drains_past_the_stall_bound() -> None:
    """Close waits on progress, not on the whole backlog.

    Three tasks each settle well inside the bound but together outlast it.
    Mutation proof: computing one deadline for the whole drain (the bound
    before this fix) fails here with ``UnsettledStoreWriterError``; restoring
    the progress-restarted deadline passes.
    """
    bound_seconds = 2.0
    task_seconds = 1.2
    writer = _SliceWriter(name="slow-writer", shutdown_timeout_seconds=bound_seconds)
    written: list[int] = []

    def _slow_write(index: int) -> None:
        time.sleep(task_seconds)
        written.append(index)

    for index in range(3):
        writer.submit(
            StoreWriteTask(
                write=lambda index=index: _slow_write(index),
                release=lambda: None,
            )
        )
    started = time.monotonic()
    writer.close()
    assert written == [0, 1, 2]
    assert time.monotonic() - started > bound_seconds


@pytest.mark.unit
def test_a_store_mutation_logs_its_stage_breakdown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every mutation names the time each stage took, not just the total.

    A fast mutation reports at debug level and a slow one at warning, so a
    stall is attributable to the stage that held it.

    Mutation proof: dropping the ``clock.report()`` call fails here on the
    missing event; restoring it passes.
    """
    from ..indexer import _streaming

    lifecycle = StoreMutationLifecycle(
        prepare=lambda: True,
        mark_applied=lambda: None,
        confirm=lambda: None,
        confirm_when_stored=True,
    )
    with caplog.at_level("DEBUG", logger=_streaming.__name__):
        execute_store_mutation(lambda: None, lifecycle, after_acknowledgement=None)
    [record] = [
        record
        for record in caplog.records
        if "event=store_mutation_timed" in record.getMessage()
    ]
    message = record.getMessage()
    for stage in ("prepare_s=", "store_write_s=", "acknowledge_s=", "elapsed_s="):
        assert stage in message
