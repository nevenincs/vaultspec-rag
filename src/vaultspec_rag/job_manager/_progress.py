"""Concrete job-manager responsibility owner."""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from typing import TYPE_CHECKING

from ..job_models import (
    DesiredJobState,
    IndexResilienceSnapshot,
    JobOutcome,
    JobOutcomeStatus,
    JobProgress,
    JobState,
    ProcessResourceSnapshot,
)
from ..service_quiesce import QuiesceAdmissionClosedError
from ._persistence import SnapshotTransition, ordered_stamp
from .state import (
    JobManagerState,
    JobRuntimeOwner,
    assign_runtime_owner,
)

if TYPE_CHECKING:
    import asyncio
    import threading

    from ..job_control import RunControlToken
    from .models import ProgressUpdate, ResourceUpdate
    from .state import AttemptExit

logger = logging.getLogger("vaultspec_rag.jobs")


class JobManagerProgress(JobManagerState):
    def start_attempt(
        self,
        job_id: str,
        *,
        task: asyncio.Task[AttemptExit],
        control: RunControlToken,
    ) -> JobOutcome:
        """Atomically claim and start the queued attempt for one exact job."""
        command = "start_attempt"
        with self._lock:
            backup = self._capture_state_locked()
            managed = self._active.get(job_id)
            if managed is None:
                return self._error(command, "job_not_found", "The job was not found.")
            if (
                not self._accepting_dispatch
                or managed.snapshot.state is not JobState.QUEUED
                or managed.snapshot.desired_state is not DesiredJobState.RUNNING
            ):
                return self._error(
                    command,
                    (
                        "dispatch_stopped"
                        if not self._accepting_dispatch
                        else "invalid_transition"
                    ),
                    (
                        "Managed dispatch is stopped for service shutdown."
                        if not self._accepting_dispatch
                        else "Only queued work with running desired state can start."
                    ),
                    managed,
                )
            if managed.runtime.task is not None:
                return self._error(
                    command,
                    "runtime_already_owned",
                    "The current attempt already has a runtime owner.",
                    managed,
                )

            try:
                ticket = self._quiesce_controller.acquire_ticket()
            except QuiesceAdmissionClosedError:
                return self._error(
                    command,
                    "quiesce_admission_closed",
                    "Service quiesce has closed compute admission.",
                    managed,
                )
            assign_runtime_owner(
                managed,
                JobRuntimeOwner(task=task, control=control, compute_ticket=ticket),
            )
            now = time.time()
            self._replace_snapshot_locked(
                managed,
                SnapshotTransition(
                    state=JobState.RUNNING,
                    desired_state=DesiredJobState.RUNNING,
                    now=now,
                    started_at=now,
                ),
            )
            persistence_error = self._persist_locked()
            if persistence_error is not None:
                if not persistence_error.published:
                    self._restore_state_locked(backup)
                return self._persistence_error(
                    command,
                    persistence_error,
                    managed.snapshot,
                )
            return JobOutcome(
                command=command,
                status=JobOutcomeStatus.OK,
                code="attempt_started",
                message="The queued attempt acquired its runtime.",
                job=self._snapshot_locked(managed),
            )

    def update_progress(
        self,
        job_id: str,
        update: ProgressUpdate,
    ) -> JobOutcome:
        """Publish progress only from the exact task owning the current attempt.

        Progress is an advisory, high-frequency signal: the mutation lands in
        memory immediately and its durable write is coalesced onto the flush
        budget rather than paid per call, so loops that publish per item never
        pay a per-call fsync. Lifecycle transitions remain synchronously
        durable and carry any deferred progress with them. When a coalesced
        flush does run here, only the write happens outside the manager lock;
        a flush failure is surfaced on the publish that attempted it while the
        in-memory progress stays authoritative for the retrying flush.
        """
        command = "update_progress"
        progress = _normalized_progress(update)
        if isinstance(progress, str):
            return self._error(
                command,
                "invalid_progress",
                progress,
            )
        with self._lock:
            managed = self._active.get(job_id)
            if managed is None:
                return self._error(command, "job_not_found", "The job was not found.")
            if (
                managed.snapshot.attempt.number != update.attempt
                or managed.runtime.task is not update.task
            ):
                return JobOutcome(
                    command=command,
                    status=JobOutcomeStatus.OK,
                    code="stale_attempt_ignored",
                    message="Progress from a stale attempt was ignored.",
                    job=self._snapshot_locked(managed),
                )
            if not managed.snapshot.state.is_live_attempt:
                return self._error(
                    command,
                    "invalid_transition",
                    "Only a live attempt can publish progress.",
                    managed,
                )
            previous = managed.snapshot
            managed.snapshot = replace(
                previous,
                revision=previous.revision + 1,
                progress=progress,
            )
            self._note_progress_mutation_locked()
            updated = JobOutcome(
                command=command,
                status=JobOutcomeStatus.OK,
                code="progress_updated",
                message="The current attempt progress was updated.",
                job=self._snapshot_locked(managed),
            )
            pending = self._begin_progress_flush_locked()
        if pending is not None:
            flush_error = self._complete_progress_flush(pending)
            if flush_error is not None:
                return self._persistence_error(
                    command,
                    flush_error,
                    self.get(job_id),
                )
        return updated

    def update_reuse(
        self,
        job_id: str,
        *,
        task: asyncio.Task[AttemptExit],
        reuse: dict[str, object],
    ) -> None:
        """Publish live reuse for the owning attempt without a write per slice."""
        with self._lock:
            managed = self._active.get(job_id)
            if (
                managed is None
                or managed.runtime.task is not task
                or not managed.snapshot.state.is_live_attempt
            ):
                return
            previous = managed.snapshot
            managed.snapshot = replace(
                previous, revision=previous.revision + 1, reuse=reuse
            )
            self._note_progress_mutation_locked()

    def flush_persistence(self) -> JobOutcome:
        """Idempotently flush the latest dirty or deferred manager generation."""
        command = "flush_persistence"
        with self._lock:
            if self._state_path is None:
                return JobOutcome(
                    command=command,
                    status=JobOutcomeStatus.OK,
                    code="persistence_disabled",
                    message="This job manager has no persistence path.",
                )
            if (
                not self._persistence_dirty
                and self._flushed_generation == self._state_generation
            ):
                return JobOutcome(
                    command=command,
                    status=JobOutcomeStatus.OK,
                    code="persistence_clean",
                    message="The latest manager generation is already durable.",
                )
            persistence_error = self._persist_locked()
            if persistence_error is not None:
                return self._persistence_error(command, persistence_error)
            return JobOutcome(
                command=command,
                status=JobOutcomeStatus.OK,
                code="persistence_flushed",
                message="The latest manager generation is durable.",
            )

    def set_worker_active(
        self,
        job_id: str,
        *,
        task: asyncio.Task[AttemptExit],
        active: bool,
        worker_thread: threading.Thread | None = None,
    ) -> bool:
        """Update worker ownership only for the currently attached attempt."""
        with self._lock:
            backup = self._capture_state_locked()
            managed = self._active.get(job_id)
            if managed is None or managed.runtime.task is not task:
                return False
            assign_runtime_owner(
                managed,
                replace(
                    managed.runtime,
                    worker_active=active,
                    worker_thread=worker_thread if active else None,
                ),
            )
            persistence_error = self._persist_locked()
            if persistence_error is not None:
                if not persistence_error.published:
                    self._restore_state_locked(backup)
                return False
            return True

    def update_execution_resources(
        self,
        job_id: str,
        *,
        task: asyncio.Task[AttemptExit],
        update: ResourceUpdate,
    ) -> bool:
        with self._lock:
            backup = self._capture_state_locked()
            managed = self._active.get(job_id)
            if managed is None or managed.runtime.task is not task:
                return False
            previous = managed.snapshot.resources
            timestamps = managed.snapshot.timestamps
            managed.snapshot = replace(
                managed.snapshot,
                timestamps=(
                    timestamps
                    if update.admission_acquired_at is None
                    else replace(
                        timestamps,
                        admission_acquired_at=ordered_stamp(
                            timestamps,
                            update.admission_acquired_at,
                            job_id=managed.snapshot.id,
                        ),
                    )
                ),
                gpu_lock_wait_seconds=(
                    managed.snapshot.gpu_lock_wait_seconds
                    if update.gpu_lock_wait_seconds is None
                    else update.gpu_lock_wait_seconds
                ),
                resources=replace(
                    previous,
                    started=(
                        previous.started if update.started is ... else update.started
                    ),
                    finished=(
                        previous.finished if update.finished is ... else update.finished
                    ),
                    index_capacity_held=(
                        previous.index_capacity_held
                        if update.index_capacity_held is None
                        else update.index_capacity_held
                    ),
                    project_lease_held=(
                        previous.project_lease_held
                        if update.project_lease_held is None
                        else update.project_lease_held
                    ),
                    writer_lock_held=(
                        previous.writer_lock_held
                        if update.writer_lock_held is None
                        else update.writer_lock_held
                    ),
                    pipeline_active=(
                        previous.pipeline_active
                        if update.pipeline_active is None
                        else update.pipeline_active
                    ),
                ),
            )
            persistence_error = self._persist_locked()
            if persistence_error is not None:
                if not persistence_error.published:
                    self._restore_state_locked(backup)
                return False
            return True

    def update_resilience(
        self,
        job_id: str,
        *,
        task: asyncio.Task[AttemptExit],
        resilience: IndexResilienceSnapshot,
        durable: bool = True,
    ) -> bool:
        """Publish resilience for the current attempt.

        Steady-state observations can share the progress flush budget because
        checkpoint recovery reads the run ledger directly.
        """
        with self._lock:
            managed = self._active.get(job_id)
            if managed is None or managed.runtime.task is not task:
                return False
            backup = self._capture_state_locked() if durable else None
            managed.snapshot = replace(
                managed.snapshot,
                resilience=resilience,
            )
            if backup is not None:
                persistence_error = self._persist_locked()
                if persistence_error is not None and not persistence_error.published:
                    self._restore_state_locked(backup)
                return persistence_error is None
            self._note_progress_mutation_locked()
            pending = self._begin_progress_flush_locked()
        return pending is None or self._complete_progress_flush(pending) is None

    def bind_rebuild_generation(
        self,
        job_id: str,
        *,
        task: asyncio.Task[AttemptExit],
        generation_id: str,
    ) -> bool:
        """Durably record the rebuild generation the attached attempt opened.

        Returns ``False`` when *task* is no longer the job's attempt or the
        record could not be persisted; the attempt must not reset then,
        because a later attempt would not know which rebuild it continues.

        A newly recorded generation is the rebuild about to discard the served
        index, so it becomes the source's controller target: a bounded
        freshness wait admitted from here on waits for this rebuild's
        certified publication rather than the publication it replaces.
        """
        if not generation_id.strip():
            raise ValueError("a rebuild generation id must be non-empty")
        with self._lock:
            backup = self._capture_state_locked()
            managed = self._active.get(job_id)
            if managed is None or managed.runtime.task is not task:
                return False
            if managed.snapshot.rebuild_generation_id == generation_id:
                return True
            managed.snapshot = replace(
                managed.snapshot, rebuild_generation_id=generation_id
            )
            persistence_error = self._persist_locked()
            if persistence_error is not None:
                if not persistence_error.published:
                    self._restore_state_locked(backup)
                return False
            target = self._snapshot_locked(managed)
        self._notify_controller_target(target)
        return True

    def update_terminal_resilience(
        self,
        job_id: str,
        *,
        attempt: int,
        resilience: IndexResilienceSnapshot,
    ) -> bool:
        """Publish settled retry truth for one exact terminal attempt."""
        with self._lock:
            backup = self._capture_state_locked()
            managed = self._get_terminal_locked(job_id)
            if (
                managed is None
                or not managed.snapshot.state.is_terminal
                or managed.snapshot.attempt.number != attempt
            ):
                return False
            managed.snapshot = replace(
                managed.snapshot,
                resilience=resilience,
            )
            persistence_error = self._persist_locked()
            if persistence_error is not None:
                if not persistence_error.published:
                    self._restore_state_locked(backup)
                return False
            return True

    def release_execution_resources(
        self,
        job_id: str,
        *,
        task: asyncio.Task[AttemptExit],
        finished: ProcessResourceSnapshot,
    ) -> bool:
        """Atomically clear worker and physical ownership for one exact attempt."""
        with self._lock:
            managed = self._active.get(job_id)
            if managed is None or managed.runtime.task is not task:
                return False
            assign_runtime_owner(
                managed,
                replace(
                    managed.runtime,
                    worker_active=False,
                    worker_thread=None,
                    compute_ticket=None,
                ),
            )
            managed.snapshot = replace(
                managed.snapshot,
                resources=replace(
                    managed.snapshot.resources,
                    finished=finished,
                    index_capacity_held=False,
                    project_lease_held=False,
                    writer_lock_held=False,
                    pipeline_active=False,
                ),
            )
            persistence_error = self._persist_locked()
            # Physical release is irreversible. Retaining truthful cleared
            # ownership in memory lets finish/acknowledge immediately retry
            # the complete generation instead of restoring stale held flags.
            return persistence_error is None


def _normalized_progress(update: ProgressUpdate) -> JobProgress | str:
    """Adapt one publication request to the canonical progress record.

    What counts as valid progress is the record's own rule, applied by
    constructing it, so this boundary cannot drift from what the rest of the
    service and the persisted state already accept. Only two things belong
    here: the surrounding whitespace a caller's step label may carry, and the
    translation of a rejection into a message an API caller can act on.

    A label that is not a string at all cannot be stripped; it is forwarded
    untouched so the record rejects it by the same rule that rejects an empty
    one, rather than surfacing an attribute error to the caller.
    """
    try:
        step = update.step.strip()
    except AttributeError:
        step = update.step
    try:
        return JobProgress(
            step=step,
            completed=update.completed,
            total=update.total,
            last_updated=time.time(),
        )
    except ValueError as exc:
        return str(exc)
