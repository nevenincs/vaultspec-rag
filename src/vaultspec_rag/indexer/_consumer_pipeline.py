"""Bounded CPU-produce / single GPU-consume pipeline for code chunks.

The producers (spawned worker processes or the in-process serial path) read,
hash, and chunk source files while one dedicated consumer thread encodes
weighted slices and one CPU writer stores them in order.
Everything that keeps that handshake alive - the
bounded queue, the consumer thread's lifecycle, and turning one file's chunks
into segments the queue will admit - lives here rather than on the indexer,
which owns only the per-run state (support measurement, memory budget,
preprocess accounting) this pipeline reads and writes through the callables
it is constructed with.
"""

from __future__ import annotations

import hashlib
import logging
import queue
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import partial
from threading import Lock
from typing import TYPE_CHECKING, NamedTuple

from .._code_work_eta import CODE_EMBED_STEP, CodeChunkWork, CodeWorkProgressReporter
from .._job_errors import JobError, JobErrorKind
from ..job_control import NO_RUN_CONTROL, RunControlSignal
from ._chunk_producer import (
    CONTROL_POLL_SECONDS,
    SegmentSubmission,
    SingleProductionOptions,
    WeightedCodeSegmentQueue,
    drain_code_chunks,
    partition_batch_work,
)
from ._content_policy import AdmissionReason
from ._file_state import FileStateKind
from ._run_checkpoint import CodeRunConfiguration
from ._run_ledger_models import CommitUnitKind, ledger_read_scope
from ._slicing import iter_code_file_segments, iter_weighted_code_slices
from ._streaming import (
    EncodeBucketReporter,
    UnsettledStoreWriterError,
    _release_cuda_cache,
    _SliceWriter,
    encode_and_upsert_code_slice,
    report_forward_entry,
    report_forward_exit,
)
from ._streaming_types import CodeFileSegmentRequest, CodeSliceRequest

if TYPE_CHECKING:
    import contextlib
    import pathlib
    import threading
    from collections.abc import Callable, Iterable, Iterator

    from .._store_models import CodeChunk
    from ..embeddings import EmbeddingModel
    from ..job_control import RunControl
    from ..memory_probe import MemoryBudgetSnapshot, MemoryProbe
    from ..progress import ProgressReporter
    from ..store_runtime import VaultStore
    from ._chunk_producer import CodeChunkProducer
    from ._chunk_worker import FileChunkResult
    from ._generation_lifecycle import CodeGenerationLifecycle
    from ._reuse import DonorReuseContext, ReuseStats
    from ._run_checkpoint import CodeRunCheckpoint
    from ._run_policy import RunPolicy
    from ._streaming_types import CodeFileSegment, WeightedCodeSlice

logger = logging.getLogger(__name__)

# Upper bound on how long pipeline shutdown waits for the GPU consumer thread
# to drain its final batch and terminate. Generous enough for any healthy
# final encode (a couple of slices) yet finite, so a wedged CUDA/Qdrant call
# escalates to a raised error instead of hanging the producer and holding the
# indexer's writer lock forever (#155).
_CONSUMER_SHUTDOWN_TIMEOUT_S = 300.0

#: Conservative chunks-per-file factor for the pre-pool disk pre-flight;
#: a measured large mixed-language tree averaged ~12 chunks per source file.
_CHUNKS_PER_FILE_ESTIMATE = 12

# The digest a zero-byte source hashes to. Comparing against it identifies an
# empty read exactly, from the hash the chunk worker already returned, without
# re-reading a file that may still be mid-write.
_EMPTY_SOURCE_DIGEST = hashlib.blake2b(b"").hexdigest()


class UnsettledCodeConsumerError(RuntimeError):
    """The code consumer or its writer remained live after bounded shutdown."""


class CodePipelineLimits(NamedTuple):
    """Frozen weighted limits shared by code-index producers and consumer."""

    segment_max_chunks: int
    segment_max_bytes: int
    queue_max_chunks: int
    queue_max_bytes: int
    slice_max_chunks: int
    slice_max_bytes: int
    dense_dimension: int
    sparse_enabled: bool
    sparse_dimension: int
    encode_batch_size: int
    flush_slices: int

    @property
    def run_configuration(self) -> CodeRunConfiguration:
        """Project the limits a resumed generation must be compatible with."""
        return CodeRunConfiguration(
            segment_max_chunks=self.segment_max_chunks,
            segment_max_bytes=self.segment_max_bytes,
            queue_max_chunks=self.queue_max_chunks,
            queue_max_bytes=self.queue_max_bytes,
            slice_max_chunks=self.slice_max_chunks,
            slice_max_bytes=self.slice_max_bytes,
            sparse_enabled=self.sparse_enabled,
            sparse_dimension=self.sparse_dimension,
            encode_batch_size=self.encode_batch_size,
            flush_slices=self.flush_slices,
        )


class ChunkEmbedResult(NamedTuple):
    """What one chunk+embed pipeline run produced, for the caller to commit."""

    new_ids: set[str]
    total: int
    metadata: dict[str, str]
    reuse_stats: ReuseStats | None


@dataclass(frozen=True, slots=True)
class CodePipelineBindings:
    """Stable collaborators and run-accounting callbacks for one pipeline."""

    root_dir: pathlib.Path
    model: EmbeddingModel
    store: VaultStore
    producer: CodeChunkProducer
    lifecycle: CodeGenerationLifecycle
    gpu_lock: threading.Lock | None
    begin_memory_budget: Callable[[], None]
    sample_memory_budget: Callable[[str], MemoryBudgetSnapshot]
    forward_peak_recording: Callable[[], contextlib.AbstractContextManager[None]]
    fail_cuda_oom: Callable[[str, BaseException], None]
    begin_support_measurement: Callable[[Iterable[pathlib.Path]], None]
    measure_code_segments: Callable[
        [Iterable[CodeFileSegment]], Iterator[CodeFileSegment]
    ]
    record_extracted_bytes: Callable[[int], None]
    record_preprocess_result: Callable[[FileChunkResult], None]


@dataclass(frozen=True, slots=True)
class CodePipelineRun:
    """Per-run inputs shared by the producer and GPU consumer."""

    reporter: ProgressReporter
    checkpoint: CodeRunCheckpoint
    limits: CodePipelineLimits
    content_epoch: str | None
    ingest_wait: bool = True
    run_control: RunControl = NO_RUN_CONTROL


@dataclass(frozen=True, slots=True)
class _WeightedConsumerRun:
    """Mutable accounting and immutable controls shared by one consumer thread."""

    segment_queue: WeightedCodeSegmentQueue
    consumer_exceptions: list[BaseException]
    limits: CodePipelineLimits
    new_ids: set[str]
    total: list[int]
    metadata: dict[str, str]
    checkpoint: CodeRunCheckpoint | None
    ingest_wait: bool
    run_control: RunControl
    donor_reuse: DonorReuseContext | None
    reporter: ProgressReporter
    pending_file_end_paths: set[str] = field(default_factory=set)
    completed_file_paths: set[str] = field(default_factory=set)
    progress_lock: Lock = field(default_factory=Lock)
    chunk_work: CodeChunkWork | None = None


def _track_chunk_work(
    reporter: ProgressReporter, total_files: int, retained_chunks: int
) -> CodeChunkWork | None:
    if not isinstance(reporter, CodeWorkProgressReporter):
        return None
    from ..config._settings import get_config
    from ..index_profiles import get_index_support_profile

    profile = get_index_support_profile(get_config().index_support_profile)
    work = CodeChunkWork(total_files, retained_chunks, profile.code.generated_chunks)
    reporter.track_code_work(work)
    return work


class CodeConsumerPipeline:
    """Own one root's bounded code chunk-production and GPU-encode pipeline.

    Stable dependencies (the model, the store, the producer, the generation
    lifecycle) are bound once at construction, mirroring the indexer's other
    long-lived collaborators. Per-run support measurement, memory budget, and
    preprocess accounting stay owned by the indexer and are reached only
    through the callables passed in here, so this pipeline never mutates
    state it does not own.
    """

    def __init__(self, bindings: CodePipelineBindings) -> None:
        """Bind the pipeline to one root's model, store, and run bookkeeping.

        Args:
            root_dir: Project root every produced path is relative to.
            model: Embedding model the GPU consumer encodes with.
            store: Vector store the consumer upserts confirmed slices into.
            producer: The root's chunk producer, shared with the caller.
            lifecycle: The root's generation lifecycle, for drift ownership
                and checkpoint content-hash normalization.
            gpu_lock: Optional lock serializing GPU operations with search.
            begin_memory_budget: Freeze and sample one run's memory budget.
            sample_memory_budget: Enforce the current budget at a label.
            forward_peak_recording: Context manager routing this thread's
                forward-peak captures into the run's budget.
            fail_cuda_oom: Translate allocator exhaustion through the budget.
            begin_support_measurement: Measure a run's source dimensions.
            measure_code_segments: Measure generated workload per segment.
            record_extracted_bytes: Add extractor output bytes to the run.
            record_preprocess_result: Score one worker result's disposition.
        """
        self._root_dir = bindings.root_dir
        self._model = bindings.model
        self._store = bindings.store
        self._producer = bindings.producer
        self._lifecycle = bindings.lifecycle
        self._gpu_lock = bindings.gpu_lock
        self._begin_memory_budget = bindings.begin_memory_budget
        self._sample_memory_budget = bindings.sample_memory_budget
        self._forward_peak_recording = bindings.forward_peak_recording
        self._fail_cuda_oom = bindings.fail_cuda_oom
        self._begin_support_measurement = bindings.begin_support_measurement
        self._measure_code_segments = bindings.measure_code_segments
        self._record_extracted_bytes = bindings.record_extracted_bytes
        self._record_preprocess_result = bindings.record_preprocess_result

    def resolve_limits(self) -> CodePipelineLimits:
        """Freeze code segment, queue, slice, and model limits."""
        from ..config._settings import get_config
        from ..store_schema import effective_sparse_dim

        config = get_config()
        sparse_enabled = bool(config.sparse_enabled)
        sparse_dimension = effective_sparse_dim(self._model)
        return CodePipelineLimits(
            segment_max_chunks=int(config.index_segment_max_chunks),
            segment_max_bytes=int(config.index_segment_max_bytes),
            queue_max_chunks=int(config.index_queue_max_chunks),
            queue_max_bytes=int(config.index_queue_max_bytes),
            slice_max_chunks=int(config.index_queue_max_chunks),
            slice_max_bytes=int(config.index_queue_max_bytes),
            dense_dimension=int(config.embedding_dimension),
            sparse_enabled=sparse_enabled,
            sparse_dimension=sparse_dimension,
            encode_batch_size=int(config.embedding_code_encode_batch_size),
            flush_slices=max(1, int(config.index_cache_flush_slices)),
        )

    def _resolve_donor_for_run(
        self, run: CodePipelineRun
    ) -> tuple[ReuseStats | None, DonorReuseContext | None]:
        """Resolve one donor context outside the GPU lock and attach live reporting."""
        from ._donor_candidates import CollectionKind
        from ._reuse import ReuseTelemetrySink, resolve_donor_reuse

        reuse_stats, donor_reuse = resolve_donor_reuse(
            self._root_dir,
            CollectionKind.CODE,
            self._store,
            expected_content_epoch=run.content_epoch or "",
        )
        if reuse_stats is not None and isinstance(run.reporter, ReuseTelemetrySink):
            reuse_stats.on_snapshot = run.reporter.reuse_observed
            reuse_stats.publish()
        return reuse_stats, donor_reuse

    def run(self, paths: list[pathlib.Path], run: CodePipelineRun) -> ChunkEmbedResult:
        """Overlap bounded CPU production with one weighted GPU consumer."""
        reporter = run.reporter
        checkpoint = run.checkpoint
        limits = run.limits
        run_control = run.run_control
        reuse_stats, donor_reuse = self._resolve_donor_for_run(run)
        new_ids: set[str] = set()
        new_ids.update(
            checkpoint.ledger.iter_point_ids(
                checkpoint.generation_id, unit_kind=CommitUnitKind.UPSERT
            )
        )
        metadata: dict[str, str] = {}
        total = [len(new_ids)]
        self._begin_support_measurement(paths)
        self._store.disk_headroom_preflight(len(paths) * _CHUNKS_PER_FILE_ESTIMATE)
        run_control.checkpoint()
        # Count confirmed consumer output and durably resolved source outcomes
        # that produce no chunks, against the admitted file total.
        reporter.phase_start(CODE_EMBED_STEP, len(paths))
        chunk_work = None
        try:
            if not paths:
                return ChunkEmbedResult(new_ids, total[0], metadata, reuse_stats)
            chunk_work = _track_chunk_work(reporter, len(paths), total[0])
            self._begin_memory_budget()
            segment_queue = WeightedCodeSegmentQueue(
                max_chunks=limits.queue_max_chunks,
                max_bytes=limits.queue_max_bytes,
            )
            consumer_exceptions: list[BaseException] = []
            consumer_run = _WeightedConsumerRun(
                segment_queue=segment_queue,
                consumer_exceptions=consumer_exceptions,
                limits=limits,
                new_ids=new_ids,
                total=total,
                metadata=metadata,
                checkpoint=checkpoint,
                ingest_wait=run.ingest_wait,
                run_control=run_control,
                donor_reuse=donor_reuse,
                reporter=reporter,
                chunk_work=chunk_work,
            )
            consumer = self._spawn_weighted_consumer(consumer_run)

            def _publish_result(result: FileChunkResult) -> bool:
                return self._enqueue_code_result(
                    result,
                    consumer_run=consumer_run,
                    consumer=consumer,
                )

            producer_exception: BaseException | None = None
            try:
                batch_groups, singles = partition_batch_work(
                    paths,
                    self._root_dir,
                    self._producer.prep_context(),
                    run_control=run_control,
                )
                if batch_groups:
                    self._producer.produce_batch_groups(
                        batch_groups,
                        _publish_result,
                        run_control=run_control,
                    )
                if singles:
                    self._producer.produce_singles(
                        singles,
                        SingleProductionOptions(
                            publish_result=_publish_result,
                            consumer_failed=lambda: (
                                bool(consumer_exceptions) or not consumer.is_alive()
                            ),
                            total=total,
                            run_control=run_control,
                        ),
                    )
            except BaseException as exc:
                producer_exception = exc
            finally:
                self._finish_weighted_consumer(
                    consumer,
                    segment_queue,
                    consumer_exceptions,
                    producer_exception,
                    checkpoint,
                )
        finally:
            if reuse_stats is not None:
                reuse_stats.on_snapshot = None
            if chunk_work is not None:
                chunk_work.finish()
            reporter.phase_end()
        run_control.checkpoint()
        # The accumulator began with resumed IDs, not just this attempt's
        # writes. Durable drift repair may have deleted some of those while
        # the consumer ran. Keep identities the final manifest owns again,
        # including a source that returned to a previously indexed digest.
        superseded = self._lifecycle.drift_owner.superseded_point_ids
        if superseded:
            retained = checkpoint.ledger.iter_retained_point_ids(
                checkpoint.generation_id
            )
            new_ids.difference_update(superseded.difference(retained))
        return ChunkEmbedResult(new_ids, total[0], metadata, reuse_stats)

    def raise_code_result_failure(
        self,
        result: FileChunkResult,
        checkpoint: CodeRunCheckpoint | None,
    ) -> None:
        """Record and raise a typed failure for a non-indexable file result."""
        if self._record_empty_source(result, checkpoint):
            return
        if self._record_vanished_source(result, checkpoint):
            return
        if self._record_skipped_source(result, checkpoint):
            return
        failure = self._code_result_failure(result)
        if failure is None:
            return
        failure_state, failure_kind, detail = failure
        if checkpoint is not None:
            checkpoint.record_processing_failure(
                result.rel_path,
                failure_state,
                detail,
                content_hash=self._lifecycle.checkpoint_content_hash(
                    result.content_hash
                ),
            )
        raise JobError(failure_kind, detail)

    @staticmethod
    def _code_result_failure(
        result: FileChunkResult,
    ) -> tuple[FileStateKind, JobErrorKind, str] | None:
        """Return the durable state and typed error for a failed file result."""
        if result.chunks:
            return None
        # The path is the operator's only handle on the fix: the run fails
        # as a whole, and the rule is to correct the content or its parser.
        detail = f"admitted code source {result.rel_path} produced no indexable chunks"
        if result.preprocess_status == "ok":
            return (
                FileStateKind.EXTRACT_RETRYABLE,
                JobErrorKind.EXTRACTION_RETRYABLE,
                detail,
            )
        return (FileStateKind.CHUNK_FAILED, JobErrorKind.CHUNK_FAILED, detail)

    def _record_vanished_source(
        self,
        result: FileChunkResult,
        checkpoint: CodeRunCheckpoint | None,
    ) -> bool:
        """Converge a deleted source instead of failing the run over it.

        A tree under active edit loses files between the walk that enumerates
        them and the read that chunks them. That is not a chunking defect -
        there is nothing left to chunk - and failing the job for it let one
        deleted file end an entire indexing run, repeatedly, on a tree somebody
        was working in.

        The reasoning is the sibling of the empty-source convergence above: the
        file is absent from this generation, the purge that follows drops the
        points it used to own, and a file that comes back is re-enumerated and
        indexed again on the next pass. A read that fails for any other reason
        is untouched and still ends the run, because an unreadable tree cannot
        be published as a complete one.

        Returns:
            True when the result was a vanished source and has been recorded.
        """
        from ._chunk_worker import VANISHED_SOURCE_STATUS

        if result.preprocess_status != VANISHED_SOURCE_STATUS:
            return False
        if checkpoint is not None:
            if self._lifecycle.drift_owner.retire_retained_outcome(
                result.rel_path, remove_path=True
            ):
                return True
            checkpoint.record_processing_failure(
                result.rel_path,
                FileStateKind.EXTRACT_RETRYABLE,
                result.preprocess_reason or "source vanished before it was read",
                content_hash=None,
            )
            # A path this generation holds no evidence for can never receive
            # the storage-confirmed deletion that resolves a state row, so the
            # outcome just recorded would wedge finalization over a file that
            # contributed nothing. Where the path IS owned, the row stays and
            # the stale purge resolves it.
            checkpoint.ledger.forget_unevidenced_path(
                checkpoint.generation_id, result.rel_path
            )
        return True

    def _record_skipped_source(
        self,
        result: FileChunkResult,
        checkpoint: CodeRunCheckpoint | None,
    ) -> bool:
        """Converge a source the preprocessor declined under ``on_error=skip``.

        ``skipped`` is the operator's own disposition already applied: the
        rule failed, and the configuration said carry on. Ending the run over
        it defeats the setting, and ending it under a ``retryable`` label a
        permanently unparseable file can never satisfy makes every later run
        die on the same document.

        Recorded as a policy rejection against the hash that evidenced it, so
        finalization can resolve it and a file whose content later changes is
        classified again rather than staying refused forever. A rule that must
        stop the run still does - ``on_error = "fail"`` raises in the runner
        and never reaches this seam.

        Returns:
            True when preprocessing skipped the result and it was recorded.
        """
        if result.preprocess_status != "skipped":
            return False
        if checkpoint is not None:
            self._lifecycle.drift_owner.retire_retained_outcome(
                result.rel_path, remove_path=False
            )
            checkpoint.record_policy_rejection(
                result.rel_path,
                AdmissionReason.PREPROCESS_SKIPPED,
                content_hash=self._lifecycle.checkpoint_content_hash(
                    result.content_hash
                ),
            )
        logger.debug(
            "Converged preprocessor-skipped source %s: %s",
            result.rel_path,
            result.preprocess_reason or "preprocessor skipped the file",
        )
        return True

    def _record_empty_source(
        self,
        result: FileChunkResult,
        checkpoint: CodeRunCheckpoint | None,
    ) -> bool:
        """Converge an empty source instead of failing the run over it.

        A file that reads as zero bytes, or as nothing but whitespace, yields
        no chunks, which is not a chunking defect - there was nothing to chunk.
        Treating it as one let a single file caught mid-save abort an entire
        indexing job, which is how one editor save became a failed generation
        and, through resume, a sustained outage. A package marker holding only
        a newline did the same to every full code index of its root.

        The rejection is stable only against the hash that evidenced it, so a
        file caught mid-save converges against the empty hash and is classified
        again under its real content once the save lands, while a genuinely
        empty file keeps that hash and stays converged. Neither retries
        forever, and neither needs the run to fail.

        Returns:
            True when the result was an empty source and has been recorded.
        """
        if result.chunks or not (
            result.blank or result.content_hash == _EMPTY_SOURCE_DIGEST
        ):
            return False
        if checkpoint is not None:
            self._lifecycle.drift_owner.retire_retained_outcome(
                result.rel_path, remove_path=False
            )
            checkpoint.record_policy_rejection(
                result.rel_path,
                AdmissionReason.SOURCE_EMPTY,
                content_hash=self._lifecycle.checkpoint_content_hash(
                    result.content_hash
                ),
            )
        logger.debug(
            "Converged empty source %s with no indexable content",
            result.rel_path,
        )
        return True

    def _enqueue_code_result(
        self,
        result: FileChunkResult,
        *,
        consumer_run: _WeightedConsumerRun,
        consumer: threading.Thread,
    ) -> bool:
        """Drain one file result into bounded weighted segments."""
        limits = consumer_run.limits
        checkpoint = consumer_run.checkpoint
        run_control = consumer_run.run_control
        run_control.checkpoint()
        self._record_preprocess_result(result)
        self.raise_code_result_failure(result, checkpoint)
        if consumer_run.chunk_work is not None:
            consumer_run.chunk_work.produced_file(len(result.chunks))
        if not result.chunks:
            self._advance_file_progress(consumer_run, 1)
        if result.preprocess_status == "ok":
            self._record_extracted_bytes(
                sum(len(chunk.content.encode("utf-8")) for chunk in result.chunks)
            )
        consumer_run.metadata[result.rel_path] = result.content_hash
        segments = iter_code_file_segments(
            CodeFileSegmentRequest(
                chunks=drain_code_chunks(result.chunks),
                max_chunks=limits.segment_max_chunks,
                max_bytes=limits.segment_max_bytes,
                dense_dimension=limits.dense_dimension,
                sparse_enabled=limits.sparse_enabled,
                sparse_dimension=limits.sparse_dimension,
                run_control=run_control,
            )
        )
        measured_segments = self._measure_code_segments(segments)
        return self._producer.submit_segments(
            measured_segments,
            SegmentSubmission(
                segment_queue=consumer_run.segment_queue,
                consumer=consumer,
                consumer_exceptions=consumer_run.consumer_exceptions,
                on_wait=self._sample_memory_budget,
                run_control=run_control,
                run_policy=(checkpoint.run_policy if checkpoint is not None else None),
            ),
        )

    def _iter_consumer_segments(
        self,
        segment_queue: WeightedCodeSegmentQueue,
        *,
        writer: _SliceWriter,
        run_control: RunControl = NO_RUN_CONTROL,
    ) -> Iterator[CodeFileSegment]:
        """Yield queued segments until the producer supplies its sentinel."""
        while True:
            run_control.checkpoint()
            try:
                segment = segment_queue.get(timeout=CONTROL_POLL_SECONDS)
            except queue.Empty:
                if writer.failure is not None:
                    raise writer.failure from None
                self._sample_memory_budget("code consumer queue wait")
                continue
            run_control.checkpoint()
            if segment is None:
                return
            yield segment

    def _record_confirmed_slice(
        self,
        segments: tuple[CodeFileSegment, ...],
        consumer_run: _WeightedConsumerRun,
        chunks: list[CodeChunk],
    ) -> None:
        """Persist the file units covered by one confirmed store mutation.

        Routed through the drift owner rather than straight at the checkpoint:
        the store write has already been confirmed here, so a path that moved
        since its digest was observed must be superseded and re-recorded, not
        allowed to fail a run that has otherwise succeeded.
        """
        if consumer_run.checkpoint is not None:
            self._lifecycle.drift_owner.record_segments(segments, consumer_run.metadata)
        consumer_run.reporter.confirmed_chunks(len(chunks))
        consumer_run.run_control.checkpoint()
        consumer_run.new_ids.update(chunk.id for chunk in chunks)
        consumer_run.total[0] += len(chunks)
        self._advance_completed_files(consumer_run, segments)

    def _consume_weighted_slice(
        self,
        weighted_slice: WeightedCodeSlice,
        *,
        slice_index: int,
        consumer_run: _WeightedConsumerRun,
        probe: MemoryProbe,
        writer: _SliceWriter,
    ) -> None:
        """Encode one weighted slice and enqueue its ordered store mutation."""
        limits = consumer_run.limits
        checkpoint = consumer_run.checkpoint
        run_control = consumer_run.run_control
        writer.wait_for_encode_slot(
            run_control=checkpoint.run_policy if checkpoint is not None else run_control
        )
        self._sample_memory_budget(f"slice-{slice_index}-before-encode")
        slice_chunks = sorted(
            weighted_slice.chunks,
            key=lambda chunk: -len(chunk.content),
        )
        try:
            probe.checkpoint(f"slice-{slice_index}-before-encode")
            completed_slice_index = slice_index + 1
            slice_items = len(slice_chunks)
            on_storage_confirmed = partial(
                self._record_confirmed_slice,
                weighted_slice.segments,
                consumer_run,
                slice_chunks,
            )
            mutation_lifecycle = (
                checkpoint.mutation_lifecycle_for_units(
                    tuple(
                        checkpoint.unit_for(
                            segment,
                            consumer_run.metadata[segment.path],
                        )
                        for segment in weighted_slice.segments
                    )
                )
                if checkpoint is not None
                else None
            )
            before_forward = partial(
                report_forward_entry,
                consumer_run.reporter,
                slice_index,
                slice_items,
            )

            def _after_forward(kind: str) -> None:
                report_forward_exit(
                    consumer_run.reporter,
                    slice_index,
                    slice_items,
                    kind,
                )
                run_control.checkpoint()
                self._sample_memory_budget(
                    f"slice-{completed_slice_index}-after-{kind}-forward"
                )
                run_control.checkpoint()

            def _on_cuda_oom(exc: BaseException) -> None:
                self._fail_cuda_oom(
                    f"slice-{completed_slice_index}-allocator-oom",
                    exc,
                )

            # Route the lock-bracketed forward captures of this consumer
            # thread into this job's own budget, so checkpoints enforce
            # the job's demand rather than a process-wide high-water.
            with self._forward_peak_recording():
                encode_and_upsert_code_slice(
                    CodeSliceRequest(
                        chunks=slice_chunks,
                        model=self._model,
                        store=self._store,
                        gpu_lock=self._gpu_lock,
                        release_cache=(
                            completed_slice_index % limits.flush_slices == 0
                        ),
                        encode_batch_size=limits.encode_batch_size,
                        write_policy=(
                            checkpoint.run_policy.store_write_policy
                            if checkpoint is not None
                            else None
                        ),
                        ingest_wait=consumer_run.ingest_wait,
                        on_storage_confirmed=on_storage_confirmed,
                        before_forward=before_forward,
                        after_forward=_after_forward,
                        on_encode_bucket=EncodeBucketReporter(
                            consumer_run.reporter,
                            slice_index,
                            slice_items,
                        ),
                        on_cuda_oom=_on_cuda_oom,
                        run_control=run_control,
                        mutation_lifecycle=mutation_lifecycle,
                        reuse=consumer_run.donor_reuse,
                    ),
                    writer,
                )
            run_control.checkpoint()
            probe.checkpoint(f"slice-{completed_slice_index}-after-handoff")
            self._sample_memory_budget(f"slice-{completed_slice_index}-after-handoff")
        finally:
            del slice_chunks

    @staticmethod
    def _advance_completed_files(
        consumer_run: _WeightedConsumerRun,
        segments: tuple[CodeFileSegment, ...],
    ) -> None:
        """Count validated file ends once their actual durable gaps are closed."""
        with consumer_run.progress_lock:
            consumer_run.pending_file_end_paths.update(
                segment.path for segment in segments if segment.is_file_end
            )
            completed = 0
            for path in dict.fromkeys(segment.path for segment in segments):
                if (
                    path not in consumer_run.pending_file_end_paths
                    or path in consumer_run.completed_file_paths
                ):
                    continue
                checkpoint = consumer_run.checkpoint
                if checkpoint is not None and not checkpoint.ledger.file_complete(
                    checkpoint.generation_id, path
                ):
                    continue
                consumer_run.completed_file_paths.add(path)
                consumer_run.pending_file_end_paths.discard(path)
                completed += 1
            if completed:
                consumer_run.reporter.advance(completed)

    @staticmethod
    def _advance_file_progress(
        consumer_run: _WeightedConsumerRun, completed: int
    ) -> None:
        """Serialize the producer and consumer's count and publication together."""
        with consumer_run.progress_lock:
            consumer_run.reporter.advance(completed)

    def _finish_consumer_probe(
        self,
        probe: MemoryProbe | None,
        consumer_exceptions: list[BaseException],
    ) -> None:
        """Release consumer resources while retaining every cleanup failure."""
        try:
            self._sample_memory_budget("code consumer cleanup")
        except BaseException as exc:
            consumer_exceptions.append(exc)
        try:
            _release_cuda_cache()
            if probe is not None and probe.samples:
                logger.info("%s", probe.report())
        except BaseException as exc:
            consumer_exceptions.append(exc)

    def _run_weighted_consumer(
        self,
        consumer_run: _WeightedConsumerRun,
    ) -> None:
        """Run the sole weighted consumer and retain failures for the producer."""
        from ..memory_probe import MemoryProbe

        probe: MemoryProbe | None = None
        try:
            checkpoint = consumer_run.checkpoint
            ledger_reads = (
                ledger_read_scope(checkpoint.ledger.path)
                if checkpoint is not None
                else nullcontext()
            )
            probe = MemoryProbe(name="codebase-index")
            with probe, ledger_reads:
                self._sample_memory_budget("code consumer start")
                writer = _SliceWriter(
                    name="codebase-indexer-writer",
                    shutdown_timeout_seconds=_CONSUMER_SHUTDOWN_TIMEOUT_S,
                    task_scope=(
                        partial(ledger_read_scope, checkpoint.ledger.path)
                        if checkpoint is not None
                        else None
                    ),
                )
                segments = self._iter_consumer_segments(
                    consumer_run.segment_queue,
                    writer=writer,
                    run_control=consumer_run.run_control,
                )

                def _skip_committed_segment(segment: CodeFileSegment) -> bool:
                    if checkpoint is None or not checkpoint.segment_committed(
                        segment, consumer_run.metadata[segment.path]
                    ):
                        return False
                    if consumer_run.chunk_work is not None:
                        consumer_run.chunk_work.replayed_chunks(len(segment.chunks))
                    if segment.is_file_end:
                        self._advance_completed_files(consumer_run, (segment,))
                    return True

                slices = iter_weighted_code_slices(
                    segments,
                    max_chunks=consumer_run.limits.slice_max_chunks,
                    max_bytes=consumer_run.limits.slice_max_bytes,
                    run_control=consumer_run.run_control,
                    skip_segment=_skip_committed_segment,
                )
                try:
                    for slice_index, weighted_slice in enumerate(slices):
                        self._consume_weighted_slice(
                            weighted_slice,
                            slice_index=slice_index,
                            consumer_run=consumer_run,
                            probe=probe,
                            writer=writer,
                        )
                except BaseException as exc:
                    writer.abandon(discard_pending=True)
                    if isinstance(exc, RunControlSignal) and writer.failure is not None:
                        raise writer.failure from exc
                    raise
                writer.close(
                    run_control=(
                        checkpoint.run_policy
                        if checkpoint is not None
                        else consumer_run.run_control
                    ),
                    discard_pending_on_error=True,
                )
        except UnsettledStoreWriterError as exc:
            error = UnsettledCodeConsumerError(
                "codebase index writer did not terminate"
            )
            error.__cause__ = exc
            consumer_run.consumer_exceptions.append(error)
        except BaseException as exc:
            consumer_run.consumer_exceptions.append(exc)
        finally:
            self._finish_consumer_probe(probe, consumer_run.consumer_exceptions)

    def _spawn_weighted_consumer(
        self,
        consumer_run: _WeightedConsumerRun,
    ) -> threading.Thread:
        """Start the sole GPU consumer for weighted file segments."""
        import contextvars
        import threading

        # The consumer runs under a copy of the spawning attempt's context
        # so its timed GPU-lock waits accumulate on the owning job record;
        # a bare Thread would silently detach the attribution.
        consumer = threading.Thread(
            target=contextvars.copy_context().run,
            args=(self._run_weighted_consumer, consumer_run),
            name="codebase-indexer-consumer",
        )
        consumer.start()
        return consumer

    @staticmethod
    def _drain_consumer(
        consumer: threading.Thread,
        segment_queue: WeightedCodeSegmentQueue,
        run_policy: RunPolicy,
        sample_memory: Callable[[str], object] | None = None,
    ) -> None:
        """Finish normal work under the durable no-progress authority."""
        sentinel_delivered = False
        while consumer.is_alive() and not sentinel_delivered:
            run_policy.checkpoint("code consumer drain sentinel")
            timeout = min(
                CONTROL_POLL_SECONDS,
                run_policy.remaining_seconds(),
            )
            try:
                segment_queue.put(None, timeout=timeout)
            except queue.Full:
                if sample_memory is not None:
                    sample_memory("code consumer drain sentinel wait")
                continue
            sentinel_delivered = True
        while consumer.is_alive():
            run_policy.checkpoint("code consumer drain")
            consumer.join(
                timeout=min(
                    CONTROL_POLL_SECONDS,
                    run_policy.remaining_seconds(),
                )
            )
            if consumer.is_alive() and sample_memory is not None:
                sample_memory("code consumer drain wait")

    @staticmethod
    def _cleanup_consumer(
        consumer: threading.Thread,
        segment_queue: WeightedCodeSegmentQueue,
    ) -> bool:
        """Bound cleanup after a producer, control, or liveness failure."""
        deadline = time.monotonic() + _CONSUMER_SHUTDOWN_TIMEOUT_S
        while consumer.is_alive():
            try:
                segment_queue.put(None, timeout=CONTROL_POLL_SECONDS)
                break
            except queue.Full:
                if time.monotonic() >= deadline:
                    break
        consumer.join(timeout=max(0.0, deadline - time.monotonic()))
        return consumer.is_alive()

    def _finish_weighted_consumer(
        self,
        consumer: threading.Thread,
        segment_queue: WeightedCodeSegmentQueue,
        consumer_exceptions: list[BaseException],
        producer_exception: BaseException | None,
        checkpoint: CodeRunCheckpoint,
    ) -> None:
        """Stop the consumer and preserve cleanup/error precedence."""
        drain_failure: BaseException | None = None
        if producer_exception is None:
            try:
                self._drain_consumer(
                    consumer,
                    segment_queue,
                    checkpoint.run_policy,
                    self._sample_memory_budget,
                )
            except BaseException as exc:
                drain_failure = exc
        cleanup_required = producer_exception is not None or drain_failure is not None
        if cleanup_required and self._cleanup_consumer(consumer, segment_queue):
            logger.error(
                "GPU consumer cleanup did not terminate within %.0fs after "
                "failure; aborting (a CUDA or Qdrant call may be wedged)",
                _CONSUMER_SHUTDOWN_TIMEOUT_S,
            )
            error = UnsettledCodeConsumerError(
                "codebase index GPU consumer thread did not terminate"
            )
            if drain_failure is not None:
                raise error from drain_failure
            if producer_exception is not None:
                raise error from producer_exception
            raise error
        consumer_failure = next(
            (
                exc
                for exc in consumer_exceptions
                if not isinstance(exc, RunControlSignal)
            ),
            None,
        )
        # A concurrent pause can interrupt producer drain while the writer
        # is still unwinding. Rollback must see the live-writer verdict.
        if drain_failure is not None and not isinstance(
            consumer_failure, UnsettledCodeConsumerError
        ):
            raise drain_failure
        if consumer_failure is not None:
            raise consumer_failure
        if producer_exception is not None:
            raise producer_exception
        if consumer_exceptions:
            raise consumer_exceptions[0]
