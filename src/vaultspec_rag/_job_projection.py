"""Canonical state and admission-wait projections for service job records."""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import _job_values
from .job_models import JobState

if TYPE_CHECKING:
    from .job_manager.state import AdmissionWaiter

_CANONICAL_STATES = frozenset(state.value for state in JobState)
#: The phase of a running job whose attempt still waits for its slot.
AWAITING_ADMISSION_PHASE = "awaiting_admission"
_ADMISSION_SLOTS = frozenset({"encode", "index"})
_LEGACY_TERMINAL_PHASES = {
    "done": JobState.SUCCEEDED.value,
    "error": JobState.FAILED.value,
    "failed": JobState.FAILED.value,
    "cancelled": JobState.CANCELLED.value,
    "interrupted": JobState.INTERRUPTED.value,
    "skipped": JobState.SUCCEEDED.value,
    "superseded": JobState.SUCCEEDED.value,
}


def job_progress_step(record: dict[str, object]) -> str:
    progress = _job_values.mapping(record.get("progress"))
    return str(progress.get("step", "")).strip().lower()


def job_state(record: dict[str, object]) -> str:
    raw_state = record.get("state")
    if isinstance(raw_state, str):
        state = raw_state.strip().lower()
        if state:
            return state
    phase = str(record.get("phase", "")).strip().lower()
    progress_step = job_progress_step(record)
    if phase == JobState.RUNNING.value and progress_step in {
        JobState.QUEUED.value,
        JobState.PAUSED.value,
    }:
        return progress_step
    return _LEGACY_TERMINAL_PHASES.get(phase, phase or "unknown")


def job_phase(record: dict[str, object], state: str) -> str:
    """Return the truthful lifecycle phase with legacy terminal aliases.

    A running job still waiting for its admission slot has not started work,
    so its phase says so while its canonical state stays ``running``.
    """
    if job_wait_reason(record) == "admission":
        return AWAITING_ADMISSION_PHASE
    phase = str(record.get("phase", "")).strip().lower()
    if state == JobState.SUCCEEDED.value:
        return phase if phase in {"done", "skipped", "superseded"} else "done"
    if state == JobState.FAILED.value:
        return phase if phase in {"error", "failed"} else "failed"
    if state in _CANONICAL_STATES:
        return state
    return phase or state


def with_admission(
    records: list[dict[str, object]],
    waiters: tuple[AdmissionWaiter, ...],
) -> list[dict[str, object]]:
    """Stamp each admission waiter's slot and queue position onto its record.

    The admission queue is live in-process state, never persisted, so it is
    read once per request and attached here; every reader below then sees
    the same queue through :func:`job_wait_reason`.
    """
    by_id = {waiter.job_id: waiter for waiter in waiters}
    stamped: list[dict[str, object]] = []
    for record in records:
        waiter = by_id.get(str(record.get("id", "")))
        stamped.append(
            record
            if waiter is None
            else record
            | {"admission_slot": waiter.slot, "queue_position": waiter.position}
        )
    return stamped


def job_wait_reason(record: dict[str, object]) -> str | None:
    """Return what a running job waits on before it can work, or ``None``.

    ``admission`` while its attempt waits for its capacity slot, ``writer``
    while its progress step says it is queued behind the project writer.
    Admission takes precedence: a job cannot reach the writer before it is
    admitted. This is the one answer to "is this job working" for every
    reader in the service.
    """
    if job_state(record) != JobState.RUNNING.value:
        return None
    if record.get("admission_slot") in _ADMISSION_SLOTS:
        return "admission"
    if job_progress_step(record) == JobState.QUEUED.value:
        return "writer"
    return None


def job_phase_fields(record: dict[str, object], state: str) -> dict[str, object]:
    """Project the same phase and wait evidence on each service surface."""
    waiting = job_wait_reason(record)
    admission = waiting == "admission"
    return {
        "phase": job_phase(record, state),
        "waiting_on": waiting,
        "admission_slot": record.get("admission_slot") if admission else None,
        "queue_position": record.get("queue_position") if admission else None,
    }
