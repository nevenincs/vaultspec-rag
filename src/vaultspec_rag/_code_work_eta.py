"""Bounded work observations for a single streaming code-index phase."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from threading import Lock
from typing import Protocol, runtime_checkable

CODE_EMBED_STEP = "chunk + embed"

_MIN_PRODUCED_FILES = 32
_MIN_RATE_SPAN_SECONDS = 12.0
_SAMPLE_INTERVAL_SECONDS = 4.0
_RATE_WINDOW_SECONDS = 120.0
_MAX_ACK_AGE_SECONDS = 45.0
_MAX_RATE_SAMPLES = 32


@runtime_checkable
class CodeWorkProgressReporter(Protocol):
    def track_code_work(self, work: CodeChunkWork) -> None:
        """Attach work observations to the active progress phase."""


@dataclass(slots=True)
class CodeChunkWork:
    """Track code work without retaining source paths, chunks, or model state."""

    total_files: int
    retained_chunks: int
    max_chunks: int
    _produced_files: int = field(default=0, init=False)
    _produced_chunks: int = field(default=0, init=False)
    _replayed_chunks: int = field(default=0, init=False)
    _finished: bool = field(default=False, init=False)
    _acks: deque[tuple[float, int]] = field(
        default_factory=lambda: deque(maxlen=_MAX_RATE_SAMPLES), init=False
    )
    _lock: Lock = field(default_factory=Lock, init=False)

    def produced_file(self, chunks: int) -> None:
        with self._lock:
            self._produced_files += 1
            self._produced_chunks += chunks

    def replayed_chunks(self, chunks: int) -> None:
        with self._lock:
            self._replayed_chunks += chunks

    def observe_confirmation(self, at: float, completed: int) -> None:
        with self._lock:
            samples = self._acks
            if samples and at < samples[-1][0]:
                samples.clear()
            if len(samples) >= 2 and at - samples[-2][0] < _SAMPLE_INTERVAL_SECONDS:
                samples[-1] = (at, completed)
            else:
                samples.append((at, completed))
            while len(samples) > 1 and at - samples[0][0] > _RATE_WINDOW_SECONDS:
                samples.popleft()

    def finish(self) -> None:
        with self._lock:
            self._finished = True

    def estimate_seconds(self, now: float) -> float | None:
        with self._lock:
            if self._finished or len(self._acks) < 2:
                return None
            first_at, first_completed = self._acks[0]
            last_at, completed = self._acks[-1]
            span = last_at - first_at
            if (
                span < _MIN_RATE_SPAN_SECONDS
                or not 0 <= now - last_at < _MAX_ACK_AGE_SECONDS
                or completed <= first_completed
            ):
                return None
            remaining = self._remaining_chunks(completed)
            if remaining is None:
                return None
            return remaining * span / (completed - first_completed)

    def _remaining_chunks(self, completed: int) -> float | None:
        pending_files = self.total_files - self._produced_files
        if not self._produced_files or self._produced_files < min(
            self.total_files, _MIN_PRODUCED_FILES
        ):
            return None
        # Forecast only unexamined inputs. The tail uses the exact produced
        # backlog once the producer has examined every admitted file.
        estimated_total = self._produced_chunks + pending_files * (
            self._produced_chunks / self._produced_files
        )
        bounded_total = min(
            estimated_total, max(self.max_chunks, self._produced_chunks)
        )
        forecast = bounded_total - completed - self._replayed_chunks
        potential_replay = max(0, self.retained_chunks - self._replayed_chunks)
        # An unmatched saved chunk may still be skipped or may need fresh work
        # after a content change. Decline when that range dominates the result.
        if forecast <= 0 or potential_replay > forecast / 5:
            return None
        return forecast
