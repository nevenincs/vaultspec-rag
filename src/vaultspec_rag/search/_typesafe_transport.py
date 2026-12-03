"""Environment-enrolled, bounded hosted classification with quiet fallback."""

from __future__ import annotations

import atexit
import copy
import hashlib
import json
import threading
import time
import urllib.error
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from http.client import HTTPConnection, HTTPException, HTTPResponse
from typing import cast

from vaultspec_core.config import env_value

from ..config._registry import entry
from ..config._types import EnvVar
from ..operator_state._features import TypesafeState
from ..operator_state._models import TypesafeReport
from ._typesafe_answers import MODEL, Evaluation, json_mapping, validate_evaluation
from ._typesafe_cache import ResponseCache
from ._typesafe_pool import ConnectionPool

_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
MAX_REQUEST_BYTES = 128 * 1024
MAX_RESPONSE_BYTES = 128 * 1024
_ERROR_BYTES = 4096
_MODEL_PUNCTUATION = str.maketrans({"`": "\u2018", "<": "\u2039", ">": "\u203a"})
REQUEST_TIMEOUT = 5.0
_COOLDOWN = 30.0
_SLOTS = threading.BoundedSemaphore(2)
_LOCK = threading.Lock()
_POOL = ConnectionPool()
_CACHE = ResponseCache()
atexit.register(_POOL.close)


class TypesafeUnavailableError(Exception):
    """A safe reason code; never includes provider text or submitted content."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass
class _Circuit:
    fingerprint: bytes = b""
    disabled: bool = False
    retry_at: float = 0.0
    last_success: float | None = None


_CIRCUIT = _Circuit()


@dataclass
class _Flight:
    cache_key: bytes
    future: Future[tuple[bytes, dict[str, float]]] = field(default_factory=Future)


_FLIGHTS: dict[bytes, _Flight] = {}


@dataclass(frozen=True)
class _RequestBudget:
    deadline: float
    search_limited: bool


def _enrolled_key() -> str:
    """Return the key this process is enrolled with, or an empty string.

    Read from the process environment through the registry, which is the
    whole of it here. This runs in the resident service, which serves every
    root it holds at once: a key belonging to one of them is not enrolment
    for the rest, so no file is ever consulted. Whoever started this process
    resolved the credential and put it in the environment it was given.
    """
    return env_value(entry(EnvVar.TYPESAFE_API_KEY)) or ""


def _credential() -> tuple[str, bytes]:
    key = _enrolled_key()
    fingerprint = hashlib.sha256(key.encode()).digest() if key else b""
    with _LOCK:
        if _CIRCUIT.fingerprint != fingerprint:
            _CIRCUIT.fingerprint = fingerprint
            _CIRCUIT.disabled = False
            _CIRCUIT.retry_at = 0.0
            _CIRCUIT.last_success = None
            _CACHE.clear()
            _POOL.close()
        if not key:
            raise TypesafeUnavailableError("no_key")
        if _CIRCUIT.disabled:
            raise TypesafeUnavailableError("credential_disabled")
        if time.monotonic() < _CIRCUIT.retry_at:
            raise TypesafeUnavailableError("cooldown")
    return key, fingerprint


def available() -> bool:
    """Check enrollment and circuit state without creating a network client."""
    try:
        _credential()
    except TypesafeUnavailableError:
        return False
    return True


def enrollment_status() -> TypesafeReport:
    """Report redacted process-local evidence without changing any of it.

    A status read must not reset the circuit: that belongs to the request path,
    which resets it when it first sees a new key. Until then a changed key
    reports ``PENDING``, because nothing has yet been evaluated under it.
    """
    key = _enrolled_key()
    fingerprint = hashlib.sha256(key.encode()).digest() if key else b""
    with _LOCK:
        now = time.monotonic()
        current = bool(key) and _CIRCUIT.fingerprint == fingerprint
        last_success = _CIRCUIT.last_success if current else None
        retry_at = _CIRCUIT.retry_at if current else 0.0
        age = max(0.0, now - last_success) if last_success is not None else None
        needs_recovery = retry_at > 0 and (
            last_success is None or last_success < retry_at
        )
        if not key:
            state = TypesafeState.OFF
        elif not current:
            state = TypesafeState.PENDING
        elif _CIRCUIT.disabled:
            state = TypesafeState.REJECTED
        elif now < retry_at:
            state = TypesafeState.COOLDOWN
        elif age is not None and age < _CACHE.ttl and not needs_recovery:
            state = TypesafeState.ACTIVE
        else:
            state = TypesafeState.PENDING
        return TypesafeReport(
            state=state,
            model=MODEL,
            last_success_age_seconds=round(age, 1) if age is not None else None,
            retry_after_seconds=round(max(0.0, retry_at - now), 1),
            recovery_pending=state is TypesafeState.PENDING and needs_recovery,
        )


def _failed(fingerprint: bytes, permanent: bool = False) -> None:
    with _LOCK:
        if _CIRCUIT.fingerprint == fingerprint:
            _CIRCUIT.disabled |= permanent
            _CIRCUIT.retry_at = time.monotonic() + _COOLDOWN
            _CACHE.clear()
            _POOL.close()


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TypesafeUnavailableError("deadline")
    return remaining


def _check_status(
    response: HTTPResponse, connection: HTTPConnection, deadline: float
) -> None:
    """Refuse any answer but success, telling a key refusal from an edge block.

    The provider refuses a missing or invalid key with a JSON 403
    ``authentication_error``. The proxy in front of it refuses some request
    bodies with an HTML 403 before authentication runs, which says nothing
    about the key and must not disable it.
    """
    if 300 <= response.status < 400:
        raise TypesafeUnavailableError("redirect")
    if response.status == 403:
        if connection.sock is not None:
            connection.sock.settimeout(_remaining(deadline))
        try:
            detail = json_mapping(
                json_mapping(json.loads(response.read(_ERROR_BYTES))).get("detail")
            )
        except (ValueError, RecursionError):
            detail = {}
        if detail.get("error_type") != "authentication_error":
            raise TypesafeUnavailableError("content_rejected")
    if response.status != 200:
        raise urllib.error.HTTPError(
            _ENDPOINT, response.status, "http", response.headers, None
        )


def _request(
    key: str,
    payload: bytes,
    deadline: float,
    *,
    timings: dict[str, float] | None = None,
) -> bytes:
    stats = timings if timings is not None else {}
    started = time.monotonic()
    lease = _POOL.acquire(
        (hashlib.sha256(key.encode()).digest(), _ENDPOINT), _remaining(deadline)
    )
    connection = lease.connection
    reusable = False
    response = None
    try:
        stats["pool_ms"] = (time.monotonic() - started) * 1000
        stats["connections_reused"] = float(lease.reused)
        started = time.monotonic()
        if connection.sock is None:
            connection.connect()
        stats["connect_ms"] = (time.monotonic() - started) * 1000
        if connection.sock is not None:
            connection.sock.settimeout(_remaining(deadline))
        started = time.monotonic()
        connection.request(
            "POST",
            lease.target,
            body=payload,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
        )
        stats["upload_ms"] = (time.monotonic() - started) * 1000
        if connection.sock is not None:
            connection.sock.settimeout(_remaining(deadline))
        started = time.monotonic()
        response = connection.getresponse()
        stats["response_wait_ms"] = (time.monotonic() - started) * 1000
        _check_status(response, connection, deadline)
        started = time.monotonic()
        chunks: list[bytes] = []
        size = 0
        while True:
            remaining = _remaining(deadline)
            if connection.sock is not None:
                connection.sock.settimeout(remaining)
            chunk = response.read1(min(8192, MAX_RESPONSE_BYTES + 1 - size))
            if not chunk:
                if response.length not in (None, 0):
                    raise HTTPException("incomplete_response")
                stats["download_ms"] = (time.monotonic() - started) * 1000
                reusable = not response.will_close
                return b"".join(chunks)
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                raise TypesafeUnavailableError("response_size")
    finally:
        if response is not None:
            response.close()
        _POOL.release(lease, reusable=reusable)


def _successful_response(
    credential: tuple[str, bytes],
    payload: bytes,
    questions: dict[str, dict[str, object]],
    deadline: float,
    flight: _Flight,
) -> tuple[bytes, dict[str, float]]:
    key, fingerprint = credential
    stats: dict[str, float] = {}
    body = _request(key, payload, deadline, timings=stats)
    started = time.monotonic()
    raw: object = json.loads(body)
    validate_evaluation(raw, questions)
    stats["validation_ms"] = (time.monotonic() - started) * 1000
    _remaining(deadline)
    with _LOCK:
        if (
            _CIRCUIT.fingerprint == fingerprint
            and not _CIRCUIT.disabled
            and time.monotonic() >= _CIRCUIT.retry_at
        ):
            _CACHE.put(flight.cache_key, body, time.monotonic())
            _CIRCUIT.last_success = time.monotonic()
    return body, stats


def _complete_flight(
    flight: _Flight, outcome: Future[tuple[bytes, dict[str, float]]]
) -> None:
    """Release admission before delivering the completed outcome to followers."""
    with _LOCK:
        _FLIGHTS.pop(flight.cache_key, None)
        _SLOTS.release()
    if outcome.done():
        error = outcome.exception()
        if error is not None:
            flight.future.set_exception(error)
        else:
            flight.future.set_result(outcome.result())


def _is_request_scoped_failure(
    error: TypesafeUnavailableError, budget: _RequestBudget
) -> bool:
    """Distinguish rejected content and search deadlines from provider failure."""
    return error.reason == "content_rejected" or (
        error.reason == "deadline" and budget.search_limited
    )


def _run(
    credential: tuple[str, bytes],
    payload: bytes,
    questions: dict[str, dict[str, object]],
    budget: _RequestBudget,
    flight: _Flight,
) -> None:
    _, fingerprint = credential
    outcome: Future[tuple[bytes, dict[str, float]]] = Future()
    try:
        response = _successful_response(
            credential, payload, questions, budget.deadline, flight
        )
        outcome.set_result(response)
    except urllib.error.HTTPError as exc:
        permanent = exc.code in {401, 402, 403}
        exc.close()
        _failed(fingerprint, permanent)
        outcome.set_exception(
            TypesafeUnavailableError("credential_rejected" if permanent else "http")
        )
    except TypesafeUnavailableError as exc:
        # A refused body or a spent search budget belongs to this request, not
        # to the provider, so the next request stays admitted.
        request_scoped = _is_request_scoped_failure(exc, budget)
        if not request_scoped:
            _failed(fingerprint)
        outcome.set_exception(TypesafeUnavailableError(exc.reason))
    except (TimeoutError, urllib.error.URLError) as exc:
        timed_out = isinstance(exc, TimeoutError) or isinstance(
            exc.reason, TimeoutError
        )
        if not (timed_out and budget.search_limited):
            _failed(fingerprint)
        outcome.set_exception(
            TypesafeUnavailableError(
                "deadline" if timed_out else "invalid_or_unreachable"
            )
        )
    except (
        OSError,
        HTTPException,
        ValueError,
        TypeError,
        OverflowError,
        RecursionError,
    ):
        _failed(fingerprint)
        outcome.set_exception(TypesafeUnavailableError("invalid_or_unreachable"))
    finally:
        _complete_flight(flight, outcome)


def _model_state(value: object) -> object:
    """Soften edge-sensitive punctuation without changing local evidence or IDs."""
    if isinstance(value, str):
        return value.translate(_MODEL_PUNCTUATION)
    if isinstance(value, dict):
        return {
            key: _model_state(item)
            for key, item in cast("dict[str, object]", value).items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _model_state(item)
            for item in cast("list[object] | tuple[object, ...]", value)
        ]
    return value


def _payload(
    state: dict[str, object], questions: dict[str, dict[str, object]]
) -> bytes:
    try:
        payload = json.dumps(
            {"model": MODEL, "state": _model_state(state), "questions": questions},
            allow_nan=False,
            sort_keys=True,
        ).encode()
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise TypesafeUnavailableError("invalid_request") from None
    if len(payload) > MAX_REQUEST_BYTES:
        raise TypesafeUnavailableError("request_size")
    return payload


def evaluate(
    state: dict[str, object],
    questions: dict[str, dict[str, object]],
    *,
    deadline: float | None = None,
) -> Evaluation:
    """Evaluate once; resource, transport and schema failures request fallback."""
    credential = _credential()
    started = time.monotonic()
    expires = time.monotonic() + REQUEST_TIMEOUT
    search_limited = deadline is not None and deadline < expires
    if deadline is not None:
        expires = min(expires, deadline)
    _remaining(expires)
    payload = _payload(state, questions)
    _remaining(expires)
    stats = {"encode_ms": (time.monotonic() - started) * 1000}
    cache_key = hashlib.sha256(
        credential[1] + _ENDPOINT.encode() + b"\x00" + payload
    ).digest()
    started = time.monotonic()
    with _LOCK:
        body = _CACHE.get(cache_key, time.monotonic())
        flight = _FLIGHTS.get(cache_key)
        leader = body is None and flight is None
        if leader:
            if not _SLOTS.acquire(blocking=False):
                raise TypesafeUnavailableError("busy")
            flight = _Flight(cache_key)
            _FLIGHTS[cache_key] = flight
    stats["cache_lookup_ms"] = (time.monotonic() - started) * 1000
    if body is not None:
        if _credential() != credential:
            raise TypesafeUnavailableError("credential_changed")
        return replace(
            validate_evaluation(json.loads(body), questions),
            requests=0,
            input_tokens=0,
            output_tokens=0,
            cache_hits=1,
            timings=stats,
        )
    assert flight is not None
    if leader:
        worker = threading.Thread(
            target=_run,
            args=(
                credential,
                payload,
                copy.deepcopy(questions),
                _RequestBudget(expires, search_limited),
                flight,
            ),
            daemon=True,
        )
        try:
            worker.start()
        except RuntimeError:
            with _LOCK:
                _FLIGHTS.pop(cache_key, None)
                _SLOTS.release()
            flight.future.set_exception(TypesafeUnavailableError("busy"))
    started = time.monotonic()
    try:
        body, network_stats = flight.future.result(timeout=_remaining(expires))
    except TimeoutError:
        if leader and not search_limited:
            _failed(credential[1])
        raise TypesafeUnavailableError("deadline") from None
    stats["request_wait_ms" if leader else "coalesced_wait_ms"] = (
        time.monotonic() - started
    ) * 1000
    if _credential() != credential:
        raise TypesafeUnavailableError("credential_changed")
    evaluation = validate_evaluation(json.loads(body), questions)
    if leader:
        return replace(evaluation, timings={**stats, **network_stats})
    return replace(
        evaluation,
        requests=0,
        input_tokens=0,
        output_tokens=0,
        coalesced=1,
        timings=stats,
    )
