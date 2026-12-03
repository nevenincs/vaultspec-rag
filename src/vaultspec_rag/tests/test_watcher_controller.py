"""Tests for immutable watcher controller facts."""

from __future__ import annotations

import os
import random
from dataclasses import FrozenInstanceError, dataclass
from typing import TYPE_CHECKING

import pytest

from ..watcher_controller import (
    ControllerLimits,
    ControllerMeasurement,
    ControllerReason,
    ControllerScope,
    ControllerSnapshot,
    ControllerState,
    ControllerTransition,
    ScopeObservation,
    WatcherController,
)
from ..watcher_retry import (
    WatcherCircuitState,
    WatcherPathEvent,
    WatcherPathObservation,
    WatcherSource,
)
from ..watcher_retry_policy import (
    WatcherRetryPolicy,
    _WatcherRetryOptions,
)

pytestmark = pytest.mark.unit

if TYPE_CHECKING:
    from pathlib import Path


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@dataclass(frozen=True, slots=True)
class _MeasurementEvidence:
    job_backlog: int | None = None
    search_in_flight: int | None = None
    gpu_pressure: bool | None = None
    storage_available: bool | None = None
    service_quiesced: bool | None = None


def _controller(
    clock: _Clock,
    *,
    tmp_path: Path,
    scope: ControllerScope | None = None,
    limits: ControllerLimits | None = None,
    source: WatcherSource = WatcherSource.CODE,
) -> WatcherController:
    return WatcherController(
        ControllerSnapshot(
            canonical_root=str(tmp_path / "project"),
            source=source,
            state=ControllerState.IDLE,
            reason=ControllerReason.NO_PENDING_CHANGES,
            scope=scope or ControllerScope(generation=0),
            observed_at=clock.now,
        ),
        monotonic=clock,
        wall_clock=clock,
        limits=limits,
    )


def _measurement(
    clock: _Clock,
    evidence: _MeasurementEvidence | None = None,
) -> ControllerMeasurement:
    evidence = evidence or _MeasurementEvidence()
    return ControllerMeasurement(
        generation=1,
        observed_at=clock.now,
        job_backlog=evidence.job_backlog,
        search_in_flight=evidence.search_in_flight,
        gpu_pressure=evidence.gpu_pressure,
        storage_available=evidence.storage_available,
        service_quiesced=evidence.service_quiesced,
    )


def _observation(path: str = "src/example.py") -> ScopeObservation:
    return ScopeObservation(
        relative_path=path,
        source=WatcherSource.CODE,
        first_observed_at=10.0,
        latest_observed_at=12.0,
        event_kinds=frozenset({WatcherPathEvent.ADDED, WatcherPathEvent.MODIFIED}),
        generation=3,
    )


def test_unbuilt_vault_controller_stays_idle_on_empty_scope(tmp_path: Path) -> None:
    """Forcing empty scope to converge fails the idle assertion. Restored passes."""
    clock = _Clock(15.0)
    controller = _controller(clock, tmp_path=tmp_path, source=WatcherSource.VAULT)

    snapshot = controller.evaluate(_measurement(clock))

    assert snapshot.state is ControllerState.IDLE
    assert snapshot.reason is ControllerReason.NO_PENDING_CHANGES
    assert snapshot.scope.captured_generation is None


def _retry_policy(path: Path, root: Path, *, now: float) -> WatcherRetryPolicy:
    return WatcherRetryPolicy(
        path,
        _WatcherRetryOptions(
            canonical_root=os.path.normcase(str(root.resolve())),
            source=WatcherSource.CODE,
            base_seconds=1.0,
            max_seconds=8.0,
            jitter_fraction=0.0,
            failure_threshold=3,
            now=now,
        ),
    )


def _path_observation(path: str, *, observed_at: float) -> WatcherPathObservation:
    return WatcherPathObservation(
        relative_path=path,
        source=WatcherSource.CODE,
        first_observed_at=observed_at,
        latest_observed_at=observed_at,
        event_kinds=frozenset({WatcherPathEvent.MODIFIED}),
        generation=1,
    )


def test_controller_vocabulary_matches_the_public_contract() -> None:
    assert {state.value for state in ControllerState} == {
        "idle",
        "collecting",
        "ready",
        "admitted",
        "running",
        "cooling_down",
        "backpressured",
        "retrying",
        "refused",
        "converged",
        "stale",
    }
    assert {reason.value for reason in ControllerReason} == {
        "change_observed",
        "no_pending_changes",
        "coalesce_window_active",
        "quiet_tree_deadline",
        "batch_limit_reached",
        "maximum_freshness_due",
        "fair_turn_selected",
        "job_admitted",
        "job_started",
        "job_completed",
        "job_cancelled",
        "job_superseded",
        "post_success_cost_delay",
        "job_backlog",
        "search_pressure",
        "gpu_pressure",
        "storage_pressure",
        "service_quiesced",
        "retry_delay_active",
        "retry_admitted",
        "circuit_open",
        "root_missing",
        "full_reindex_required",
        "scope_state_invalid",
        "scope_capacity_exceeded",
        "controller_schema_unsupported",
        "converged",
    }


def test_scope_retains_exact_source_qualified_event_evidence() -> None:
    observation = _observation()
    scope = ControllerScope(generation=3, pending=(observation,))

    assert scope.pending == (observation,)
    assert observation.source is WatcherSource.CODE
    assert observation.event_kinds == {
        WatcherPathEvent.ADDED,
        WatcherPathEvent.MODIFIED,
    }
    field_name = "generation"
    with pytest.raises(FrozenInstanceError):
        setattr(observation, field_name, 4)


@pytest.mark.parametrize(
    "path", ["", "/absolute.py", "C:/absolute.py", "../escape.py", "src\\foreign.py"]
)
def test_scope_rejects_noncanonical_relative_paths(path: str) -> None:
    with pytest.raises(ValueError, match="relative_path"):
        _observation(path)


def test_scope_keeps_later_pending_event_for_a_captured_path() -> None:
    observation = _observation()
    scope = ControllerScope(
        generation=3,
        pending=(observation,),
        captured_generation=3,
        captured=(observation,),
    )

    assert scope.pending == scope.captured


def test_snapshot_composes_scope_measurement_transition_and_deadlines(
    tmp_path: Path,
) -> None:
    measurement = ControllerMeasurement(
        generation=9,
        observed_at=20.0,
        job_backlog=2,
        index_in_flight=1,
        search_in_flight=4,
        gpu_pressure=True,
        storage_available=True,
        service_quiesced=False,
    )
    transition = ControllerTransition(
        source_state=ControllerState.READY,
        destination_state=ControllerState.BACKPRESSURED,
        reason=ControllerReason.GPU_PRESSURE,
        wall_time=20.0,
        deadline=30.0,
        measurement_generation=measurement.generation,
    )
    snapshot = ControllerSnapshot(
        canonical_root=str(tmp_path / "project"),
        source=WatcherSource.CODE,
        state=ControllerState.BACKPRESSURED,
        reason=ControllerReason.GPU_PRESSURE,
        scope=ControllerScope(generation=3, pending=(_observation(),)),
        observed_at=20.0,
        next_decision_at=25.0,
        freshness_deadline=30.0,
        measurement=measurement,
        backpressure=(ControllerReason.GPU_PRESSURE,),
        last_transition=transition,
    )

    assert snapshot.measurement is measurement
    assert snapshot.last_transition is transition
    assert snapshot.scope.pending[0].relative_path == "src/example.py"


def test_snapshot_rejects_non_backpressure_reason_in_backpressure_evidence(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="backpressure reasons"):
        ControllerSnapshot(
            canonical_root=str(tmp_path / "project"),
            source=WatcherSource.VAULT,
            state=ControllerState.COLLECTING,
            reason=ControllerReason.CHANGE_OBSERVED,
            scope=ControllerScope(generation=1),
            observed_at=2.0,
            backpressure=(ControllerReason.CHANGE_OBSERVED,),
        )


def test_measurement_rejects_negative_counts() -> None:
    with pytest.raises(ValueError, match="counts"):
        ControllerMeasurement(generation=1, observed_at=2.0, job_backlog=-1)


def test_observation_uses_adaptive_coalescing_bounded_by_freshness(
    tmp_path: Path,
) -> None:
    clock = _Clock(12.0)
    controller = _controller(
        clock,
        limits=ControllerLimits(
            coalesce_min_seconds=2.0,
            coalesce_max_seconds=10.0,
            maximum_freshness_seconds=15.0,
        ),
        tmp_path=tmp_path,
    )
    scope = ControllerScope(generation=3, pending=(_observation(),))

    snapshot = controller.observe(scope)

    assert snapshot.state is ControllerState.COLLECTING
    assert snapshot.reason is ControllerReason.CHANGE_OBSERVED
    assert snapshot.freshness_deadline == 25.0
    assert snapshot.next_decision_at is not None
    assert snapshot.freshness_deadline is not None
    assert 14.0 <= snapshot.next_decision_at <= snapshot.freshness_deadline
    collecting = controller.evaluate(_measurement(clock))
    assert collecting.reason is ControllerReason.COALESCE_WINDOW_ACTIVE


def test_batch_limit_and_quiet_deadline_make_work_ready(
    tmp_path: Path,
) -> None:
    clock = _Clock(12.0)
    controller = _controller(
        clock, limits=ControllerLimits(batch_path_limit=1), tmp_path=tmp_path
    )
    controller.observe(ControllerScope(generation=3, pending=(_observation(),)))

    assert (
        controller.evaluate(_measurement(clock)).reason
        is ControllerReason.BATCH_LIMIT_REACHED
    )

    clock = _Clock(12.0)
    controller = _controller(clock, tmp_path=tmp_path)
    observed = controller.observe(
        ControllerScope(generation=3, pending=(_observation(),))
    )
    assert observed.next_decision_at is not None
    clock.now = observed.next_decision_at
    ready = controller.evaluate(_measurement(clock))
    assert ready.state is ControllerState.READY
    assert ready.reason is ControllerReason.QUIET_TREE_DEADLINE


@pytest.mark.parametrize(
    ("job_backlog", "search_in_flight", "gpu_pressure", "reason"),
    [
        (1, None, None, ControllerReason.JOB_BACKLOG),
        (None, 1, None, ControllerReason.SEARCH_PRESSURE),
        (None, None, True, ControllerReason.GPU_PRESSURE),
    ],
)
def test_ordinary_pressure_defers_only_to_freshness(
    tmp_path: Path,
    job_backlog: int | None,
    search_in_flight: int | None,
    gpu_pressure: bool | None,
    reason: ControllerReason,
) -> None:
    clock = _Clock(12.0)
    controller = _controller(clock, tmp_path=tmp_path)
    observed = controller.observe(
        ControllerScope(generation=3, pending=(_observation(),))
    )

    measurement = _measurement(
        clock,
        _MeasurementEvidence(
            job_backlog=job_backlog,
            search_in_flight=search_in_flight,
            gpu_pressure=gpu_pressure,
        ),
    )
    pressured = controller.evaluate(measurement)
    assert pressured.state is ControllerState.BACKPRESSURED
    assert pressured.reason is reason
    assert pressured.next_decision_at is not None
    assert observed.freshness_deadline is not None
    assert pressured.next_decision_at <= observed.freshness_deadline

    clock.now = observed.freshness_deadline
    due = controller.evaluate(measurement)
    assert due.reason is ControllerReason.MAXIMUM_FRESHNESS_DUE


@pytest.mark.parametrize(
    ("service_quiesced", "storage_available", "reason"),
    [
        (True, None, ControllerReason.SERVICE_QUIESCED),
        (None, False, ControllerReason.STORAGE_PRESSURE),
    ],
)
def test_safety_pressure_may_exceed_freshness(
    tmp_path: Path,
    service_quiesced: bool | None,
    storage_available: bool | None,
    reason: ControllerReason,
) -> None:
    clock = _Clock(400.0)
    controller = _controller(clock, tmp_path=tmp_path)
    controller.observe(ControllerScope(generation=3, pending=(_observation(),)))

    snapshot = controller.evaluate(
        _measurement(
            clock,
            _MeasurementEvidence(
                service_quiesced=service_quiesced,
                storage_available=storage_available,
            ),
        )
    )

    assert snapshot.reason is reason
    assert snapshot.next_decision_at == 405.0
    assert snapshot.freshness_deadline == 310.0


def test_retry_delay_circuit_and_retry_admission_are_deterministic(
    tmp_path: Path,
) -> None:
    clock = _Clock(12.0)
    controller = _controller(clock, tmp_path=tmp_path)
    controller.observe(ControllerScope(generation=3, pending=(_observation(),)))

    delayed = controller.evaluate(_measurement(clock), retry_at=20.0)
    assert delayed.reason is ControllerReason.RETRY_DELAY_ACTIVE
    opened = controller.evaluate(
        _measurement(clock),
        retry_at=20.0,
        circuit_state=WatcherCircuitState.OPEN,
    )
    assert opened.reason is ControllerReason.CIRCUIT_OPEN
    clock.now = 20.0
    admitted = controller.evaluate(_measurement(clock), retry_at=20.0)
    assert admitted.reason is ControllerReason.RETRY_ADMITTED


def test_open_circuit_becomes_ready_once_its_retry_time_passes(
    tmp_path: Path,
) -> None:
    # The reevaluation reports the persisted circuit, which stays open until an
    # admission moves it to half-open. Holding an elapsed open circuit in
    # retrying therefore never probed, and its decision deadline stayed due,
    # so the scheduler spun on it. Mutation: gating the open-circuit branch on
    # the circuit alone fails the READY assertion below.
    clock = _Clock(12.0)
    controller = _controller(clock, tmp_path=tmp_path)
    controller.observe(ControllerScope(generation=3, pending=(_observation(),)))

    held = controller.evaluate(
        _measurement(clock),
        retry_at=20.0,
        circuit_state=WatcherCircuitState.OPEN,
    )
    assert held.reason is ControllerReason.CIRCUIT_OPEN
    assert held.next_decision_at == 20.0

    clock.now = 20.0
    probed = controller.evaluate(
        _measurement(clock),
        retry_at=20.0,
        circuit_state=WatcherCircuitState.OPEN,
    )
    assert probed.state is ControllerState.READY
    assert probed.reason is ControllerReason.RETRY_ADMITTED


def test_open_circuit_without_a_retry_time_stays_held(
    tmp_path: Path,
) -> None:
    clock = _Clock(12.0)
    controller = _controller(clock, tmp_path=tmp_path)
    controller.observe(ControllerScope(generation=3, pending=(_observation(),)))

    held = controller.evaluate(
        _measurement(clock),
        circuit_state=WatcherCircuitState.OPEN,
    )

    assert held.state is ControllerState.RETRYING
    assert held.reason is ControllerReason.CIRCUIT_OPEN
    assert held.next_decision_at is None


def test_admission_binds_a_controller_a_change_returned_to_collection(
    tmp_path: Path,
) -> None:
    # The intake task observes changes while the manager persists the job, and
    # observation moves the controller back to collecting. Refusing to bind it
    # stranded the created job with nothing to dispatch it. Mutation: limiting
    # admission to ready raises here instead of binding.
    clock = _Clock(12.0)
    controller = _controller(
        clock, limits=ControllerLimits(batch_path_limit=1), tmp_path=tmp_path
    )
    controller.observe(ControllerScope(generation=3, pending=(_observation(),)))
    controller.evaluate(_measurement(clock))
    controller.advance(ControllerReason.FAIR_TURN_SELECTED)
    controller.observe(
        ControllerScope(
            generation=4,
            pending=(_observation(), _observation("src/later.py")),
        )
    )
    assert controller.snapshot.state is ControllerState.COLLECTING

    admitted = controller.admit("job-1")

    assert admitted.state is ControllerState.ADMITTED
    assert admitted.job_id == "job-1"


def test_admission_still_rejects_a_refused_controller(
    tmp_path: Path,
) -> None:
    clock = _Clock(12.0)
    controller = _controller(clock, tmp_path=tmp_path)
    controller.observe(ControllerScope(generation=3, pending=(_observation(),)))
    controller.refuse(ControllerReason.FULL_REINDEX_REQUIRED)

    with pytest.raises(ValueError, match="ready or collecting controller"):
        controller.admit("job-1")


def test_fair_selection_admission_start_and_successful_convergence(
    tmp_path: Path,
) -> None:
    clock = _Clock(12.0)
    controller = _controller(
        clock, limits=ControllerLimits(batch_path_limit=1), tmp_path=tmp_path
    )
    controller.observe(ControllerScope(generation=3, pending=(_observation(),)))
    controller.evaluate(_measurement(clock))

    assert (
        controller.advance(ControllerReason.FAIR_TURN_SELECTED).reason
        is ControllerReason.FAIR_TURN_SELECTED
    )
    assert controller.admit("job-1").state is ControllerState.ADMITTED
    assert (
        controller.advance(ControllerReason.JOB_STARTED).state
        is ControllerState.RUNNING
    )
    completed = controller.complete(
        ControllerScope(generation=3),
        run_duration=10.0,
        publication_duration=2.0,
    )
    assert completed.state is ControllerState.CONVERGED
    assert completed.reason is ControllerReason.CONVERGED
    assert completed.job_id is None


def test_success_with_later_work_cools_and_freshness_caps_delay(
    tmp_path: Path,
) -> None:
    clock = _Clock(12.0)
    controller = _controller(
        clock, limits=ControllerLimits(batch_path_limit=1), tmp_path=tmp_path
    )
    scope = ControllerScope(generation=3, pending=(_observation(),))
    controller.observe(scope)
    controller.evaluate(_measurement(clock))
    controller.admit("job-1")
    controller.advance(ControllerReason.JOB_STARTED)

    cooling = controller.complete(scope, run_duration=500.0, publication_duration=1.0)
    assert cooling.state is ControllerState.COOLING_DOWN
    assert cooling.reason is ControllerReason.JOB_COMPLETED
    assert cooling.next_decision_at == 132.0
    clock.now = 20.0
    assert (
        controller.evaluate(_measurement(clock)).reason
        is ControllerReason.POST_SUCCESS_COST_DELAY
    )


@pytest.mark.parametrize("running", [False, True])
def test_new_events_and_measurements_keep_active_job_identity(
    tmp_path: Path, running: bool
) -> None:
    # Mutation: returning every observation to collecting erases job identity
    # and lets scheduler evaluation call running work ready for admission.
    clock = _Clock(12.0)
    controller = _controller(
        clock, limits=ControllerLimits(batch_path_limit=1), tmp_path=tmp_path
    )
    controller.observe(ControllerScope(generation=3, pending=(_observation(),)))
    controller.evaluate(_measurement(clock))
    controller.admit("job-1")
    if running:
        controller.advance(ControllerReason.JOB_STARTED)
    expected = ControllerState.RUNNING if running else ControllerState.ADMITTED
    scope = ControllerScope(
        generation=4,
        pending=(_observation("src/later.py"),),
        captured_generation=3,
        captured=(_observation(),),
    )

    observed = controller.observe(scope)
    assert observed.state is expected
    assert observed.job_id == "job-1"
    assert observed.scope == scope
    clock.now = 1000.0
    evaluated = controller.evaluate(
        _measurement(clock),
        circuit_state=WatcherCircuitState.HALF_OPEN,
        retry_at=12.0,
    )
    assert evaluated.state is expected
    assert evaluated.job_id == "job-1"
    assert evaluated.next_decision_at is None
    assert evaluated.circuit_state is WatcherCircuitState.HALF_OPEN
    assert evaluated.retry_at == 12.0


@pytest.mark.parametrize("later_work", [False, True])
def test_success_clears_retry_metadata_from_a_half_open_attempt(
    tmp_path: Path, later_work: bool
) -> None:
    # Mutation: omitting the successful circuit/retry reset exposes a closed
    # durable policy as half-open with its expired probe deadline.
    clock = _Clock(12.0)
    controller = _controller(
        clock, limits=ControllerLimits(batch_path_limit=1), tmp_path=tmp_path
    )
    scope = ControllerScope(generation=3, pending=(_observation(),))
    controller.observe(scope)
    controller.evaluate(
        _measurement(clock), circuit_state=WatcherCircuitState.OPEN, retry_at=20.0
    )
    clock.now = 20.0
    controller.evaluate(
        _measurement(clock), circuit_state=WatcherCircuitState.OPEN, retry_at=20.0
    )
    controller.admit("job-1")
    controller.evaluate(
        _measurement(clock), circuit_state=WatcherCircuitState.HALF_OPEN, retry_at=20.0
    )
    controller.advance(ControllerReason.JOB_STARTED)
    assert controller.snapshot.circuit_state is WatcherCircuitState.HALF_OPEN
    settled = controller.complete(
        scope if later_work else ControllerScope(generation=3),
        run_duration=10.0,
        publication_duration=0.0,
    )
    assert settled.circuit_state is WatcherCircuitState.CLOSED
    assert settled.retry_at is None


@pytest.mark.parametrize("superseded", [False, True])
def test_release_restores_exact_scope(tmp_path: Path, superseded: bool) -> None:
    clock = _Clock(12.0)
    controller = _controller(
        clock, limits=ControllerLimits(batch_path_limit=1), tmp_path=tmp_path
    )
    scope = ControllerScope(generation=3, pending=(_observation(),))
    controller.observe(scope)
    controller.evaluate(_measurement(clock))
    controller.admit("job-1")
    controller.advance(ControllerReason.JOB_STARTED)

    released = controller.release(scope, superseded=superseded)

    expected = (
        ControllerReason.JOB_SUPERSEDED
        if superseded
        else ControllerReason.JOB_CANCELLED
    )
    assert released.reason is expected
    assert released.scope == scope
    assert released.job_id is None


@pytest.mark.parametrize("reason", list(ControllerReason)[-5:-1])
def test_typed_refusal_stops_admission_with_remediation(
    tmp_path: Path,
    reason: ControllerReason,
) -> None:
    clock = _Clock(12.0)
    project_parent = tmp_path / "path with spaces"
    controller = _controller(clock, tmp_path=project_parent)

    refused = controller.refuse(reason)

    assert refused.state is ControllerState.REFUSED
    assert refused.next_decision_at is None
    assert refused.remediation == (
        f"vaultspec-rag --target '{os.path.normcase(project_parent / 'project')}' "
        "index --rebuild --type code"
    )


def test_generated_pressure_sequences_never_defer_past_freshness(
    tmp_path: Path,
) -> None:
    for seed in range(64):
        generator = random.Random(seed)
        clock = _Clock(12.0)
        limits = ControllerLimits(
            coalesce_min_seconds=2.0,
            coalesce_max_seconds=30.0,
            maximum_freshness_seconds=60.0,
            measurement_reevaluation_seconds=5.0,
        )
        controller = _controller(clock, limits=limits, tmp_path=tmp_path)
        observed = controller.observe(
            ControllerScope(generation=3, pending=(_observation(),))
        )
        deadline = observed.freshness_deadline
        assert deadline is not None
        assert deadline == 70.0

        while clock.now < deadline:
            evidence = generator.choice(
                (
                    _MeasurementEvidence(job_backlog=1),
                    _MeasurementEvidence(search_in_flight=1),
                    _MeasurementEvidence(gpu_pressure=True),
                )
            )
            decision = controller.evaluate(_measurement(clock, evidence))
            assert decision.state is ControllerState.BACKPRESSURED
            next_decision = decision.next_decision_at
            assert next_decision is not None
            assert clock.now < next_decision <= deadline
            clock.now = next_decision

        due = controller.evaluate(
            _measurement(clock, _MeasurementEvidence(job_backlog=1))
        )
        assert due.state is ControllerState.READY
        assert due.reason is ControllerReason.MAXIMUM_FRESHNESS_DUE


def test_every_eligible_controller_can_claim_selection_independently(
    tmp_path: Path,
) -> None:
    controllers: list[WatcherController] = []
    for index, source in enumerate(WatcherSource):
        clock = _Clock(20.0)
        observation = ScopeObservation(
            relative_path=f"src/{source.value}.txt",
            source=source,
            first_observed_at=10.0,
            latest_observed_at=10.0,
            event_kinds=frozenset({WatcherPathEvent.MODIFIED}),
            generation=1,
        )
        controller = WatcherController(
            ControllerSnapshot(
                canonical_root=str(tmp_path / f"project-{index}"),
                source=source,
                state=ControllerState.IDLE,
                reason=ControllerReason.CONVERGED,
                scope=ControllerScope(generation=0),
                observed_at=clock.now,
            ),
            monotonic=clock,
            wall_clock=clock,
            limits=ControllerLimits(batch_path_limit=1),
        )
        controller.observe(ControllerScope(generation=1, pending=(observation,)))
        controller.evaluate(_measurement(clock))
        controllers.append(controller)

    selected = [
        controller.advance(ControllerReason.FAIR_TURN_SELECTED)
        for controller in controllers
    ]

    assert [item.source for item in selected] == list(WatcherSource)
    assert all(item.reason is ControllerReason.FAIR_TURN_SELECTED for item in selected)
    assert len({item.canonical_root for item in selected}) == len(selected)


def test_generated_durable_sequences_preserve_exact_scope_once(tmp_path: Path) -> None:
    state_path = tmp_path / "code.json"
    policy = _retry_policy(state_path, tmp_path, now=0.0)
    expected: set[str] = set()
    generator = random.Random(470)

    for step in range(80):
        observed_paths = {
            f"src/item-{generator.randrange(12)}.py"
            for _ in range(generator.randrange(1, 5))
        }
        expected.update(observed_paths)
        state = policy.mark_scope_pending(
            tuple(
                _path_observation(path, observed_at=float(step))
                for path in sorted(observed_paths)
            ),
            now=float(step),
        )
        assert {item.relative_path for item in state.pending_paths} == expected
        assert not state.unscoped_required

        decision = policy.admit_reserved(
            policy.reserve_admission(), now=float(step), job_id=f"job-{step}"
        )
        assert decision.admitted
        captured = {item.relative_path for item in policy.state.captured_paths}
        assert captured == expected
        assert not policy.state.pending_paths

        if generator.randrange(3) == 0:
            later = f"src/later-{step}.py"
            expected.add(later)
            policy.mark_scope_pending(
                (_path_observation(later, observed_at=float(step) + 0.25),),
                now=float(step) + 0.25,
            )

        generation = decision.attempt_generation
        assert generation is not None
        if generator.randrange(2) == 0:
            settled = policy.record_interrupted(generation, now=float(step) + 0.5)
            assert {item.relative_path for item in settled.pending_paths} == expected
        else:
            expected.difference_update(captured)
            settled = policy.record_success(generation, now=float(step) + 0.5)
            assert {item.relative_path for item in settled.pending_paths} == expected
        assert not settled.captured_paths
        assert not settled.unscoped_required


def test_restart_preserves_fenced_exact_scope_without_unscoped_escalation(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "code.json"
    policy = _retry_policy(state_path, tmp_path, now=0.0)
    paths = {"src/a.py", "src/b.py"}
    policy.mark_scope_pending(
        tuple(_path_observation(path, observed_at=1.0) for path in sorted(paths)),
        now=1.0,
    )
    decision = policy.admit_reserved(
        policy.reserve_admission(), now=2.0, job_id="job-restart"
    )
    assert decision.admitted

    restarted = _retry_policy(state_path, tmp_path, now=3.0)

    assert restarted.state.attempt_generation == decision.attempt_generation
    assert restarted.state.attempt_job_id == "job-restart"
    assert {item.relative_path for item in restarted.state.captured_paths} == paths
    assert not restarted.state.pending_paths
    assert not restarted.state.unscoped_required
    assert restarted.state.scope_refusal is None
