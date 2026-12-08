"""Process and port helpers for the background service.

Identity (``_is_our_service`` via a ``/health`` service-token round-trip
through the service client, with an executable-name fallback), port probes,
heartbeat staleness, the detached-daemon spawn, and graceful termination all
live here. Liveness itself does not: it is the same question the qdrant
runtime answers for a storage owner, down to the access-denied-means-alive
rule, so callers import ``pid_alive`` from ``_process_probe`` directly.

Consumers import what they use from this module by name. They once reached
these helpers through the package namespace at call time, to keep process and
socket handling off every CLI import path - but every module doing so already
imported this one at module scope for other names, so the deferral bought
nothing and only hid which module owned the behaviour.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import sysconfig
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, TypedDict, Unpack, cast

from vaultspec_core.config import VAULTSPEC_TARGET_DIR, child_environment

from .._process_probe import (
    SERVER_LAUNCH_MARKER,
    argv_of,
    bounded_call,
    iter_process_info,
    pid_alive,
    pid_argv,
    pid_cmdline,
    pid_image_matches,
    pid_image_path,
    pid_listens_on_loopback_port,
    pid_matches_start_time,
    pid_start_time,
    pid_terminated,
    send_signal,
    server_launch_option,
    server_launch_port,
    wait_for_exit,
)
from .._python_child import module_command
from .._win32 import (
    WIN_CREATE_BREAKAWAY_FROM_JOB,
    WIN_CREATE_NEW_PROCESS_GROUP,
    WIN_CREATE_NO_WINDOW,
    WIN_DETACHED_PROCESS,
)
from ..config._credentials import credential_assignments
from ..config._types import EnvVar
from ..serviceclient._transport import _try_http_health
from ._core import logger
from ._service_status import read_service_status

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..qdrant_runtime._resolve import QdrantIdentity

__all__ = [
    "_DEFAULT_GRACEFUL_DRAIN_SECONDS",
    "DaemonBreakawayError",
    "TerminationResult",
    "_call_interruptibly",
    "_is_our_service",
    "_is_service_command",
    "_may_carry_launch_witness",
    "_resolve_daemon_interpreter",
    "_spawn_service",
    "_terminate_pid",
]


@dataclass(frozen=True, slots=True)
class TerminationResult:
    """What a termination attempt actually achieved.

    ``_terminate_pid`` used to return ``None`` on every path with each
    ``os.kill`` wrapped in a blanket ``suppress(OSError)``, so a refused kill
    was indistinguishable from a successful one. Callers then deleted the
    discovery file and reported "Service stopped" over a daemon that was still
    listening, and the next ``server start`` failed on a port held by a service
    the operator had just been told was stopped. The outcome is a value now so
    the caller must look at it.

    Attributes:
        alive: Whether the target is STILL RUNNING once the whole termination
            budget is spent. This is the field that decides success: a stop
            that leaves the service running is a failure.
        signal_denied: Whether the OS refused this process permission to
            signal the target (Windows ``ERROR_ACCESS_DENIED``, POSIX
            ``EPERM``). Distinguishes "cannot touch it" - which no retry or
            longer timeout fixes, and which needs a privilege change - from
            "signalled it and it would not die".

    """

    alive: bool
    signal_denied: bool


class DaemonBreakawayError(RuntimeError):
    """The launching shell's Job Object denied daemon breakaway.

    Raised when ``CREATE_BREAKAWAY_FROM_JOB`` is refused so the daemon cannot
    be detached from the parent's Windows Job Object. Spawning anyway would
    create a daemon doomed to die when the launching shell closes (the flapping
    symptom of issue #204), so the spawn fails loudly with this actionable
    error instead of silently producing a shell-bound process.
    """


class _ServiceIdentityOptions(TypedDict, total=False):
    require_launch_witness: bool
    expected_launch_token: str | None
    probe_health: Callable[[int], dict[str, object] | None]


def _is_our_service(
    pid: int,
    port: int | None = None,
    expected_token: str | None = None,
    **options: Unpack[_ServiceIdentityOptions],
) -> bool:
    """Check if PID belongs to the daemon currently named in ``service.json``.

    Primary identity check (``port`` + ``expected_token`` supplied):
    probes ``/health`` on the port, compares ``service_token`` to
    ``expected_token`` and binds its serving PID to the target. Mismatch →
    False (positively not ours); match
    → True (positively ours); token-absent in the response → falls
    back to the executable-name check (pre-upgrade daemon, or an
    unrelated HTTP server returning 200 without a token).

    Fallback identity check (no port/token supplied, or
    token-absent in the response): on Windows uses
    ``QueryFullProcessImageNameW`` via ctypes to verify the process
    executable contains ``"python"``; on Unix inspects the process
    command line for the module name. An identity that cannot be
    read is never adopted. This legacy policy supports older observation
    callers; service stop requires the strict argument-vector witness and
    separately brackets its inspection with the OS process birth.

    Args:
        pid: Process ID to verify.
        port: TCP port to probe ``/health`` on. When ``None``, only
            the fallback executable-name check runs.
        expected_token: Token value from ``service.json`` to match
            against the ``/health`` response. When ``None``, only
            the fallback check runs.
        require_launch_witness: Require the actual resident-server argument
            vector to name the requested port even when health answers. A
            Python executable alone is not enough to authorize termination.
        expected_launch_token: When recorded, require the same launch token in
            that argument vector as well.
        probe_health: Observation used by status to share its current health
            response with the identity check.

    Returns:
        True if the process appears to be the daemon named in
        ``service.json``.

    """
    if not pid_alive(pid):
        return False

    require_launch_witness = options.get("require_launch_witness", False)
    if require_launch_witness:
        arguments = pid_argv(pid, timeout=_PROBE_BUDGET_SECONDS)
        if port is None or not _is_service_command(
            arguments, port, launch_token=options.get("expected_launch_token")
        ):
            return False

    # Primary check: token round-trip via /health. Gated on both
    # port and expected_token being non-empty; the CLI passes
    # status.get("service_token") which is None for pre-upgrade
    # daemons and falsy for daemons whose first heartbeat tick has
    # not landed yet.
    if port is not None and expected_token:
        probe = options.get("probe_health", _try_http_health)(port)
        if probe is not None:
            if probe.get("http_code") == 401:
                return False
            response_token = probe.get("service_token")
            if isinstance(response_token, str) and response_token:
                # Both sides reported a token - the comparison is
                # authoritative regardless of outcome.
                serving_pid = probe.get("pid")
                return (
                    response_token == expected_token
                    and isinstance(serving_pid, int)
                    and not isinstance(serving_pid, bool)
                    and serving_pid == pid
                )
            # Probe answered but with no token (pre-upgrade daemon,
            # or unrelated server returning 200). Fall back to the
            # executable-name path. Debug-log per the no-swallow
            # rule so the fallback is observable.
            logger.debug(
                "service_token absent on /health for pid=%d port=%d; "
                "using the process identity policy",
                pid,
                port,
            )
        # probe is None: connection failed. Fall back to exe-name
        # check (the daemon may be alive but port-bound late).

    if require_launch_witness:
        return True

    return _legacy_service_process_identity(pid)


def _legacy_service_process_identity(pid: int) -> bool:
    """Apply the legacy executable/command-line policy for older callers."""

    if sys.platform == "win32":
        image = pid_image_path(pid)
        if image is None:
            # `pid_image_path` logged why it could not read. Unknown is
            # never adopted as ours: a pid this process cannot inspect may
            # be anything, and a positive answer here authorises attaching
            # to it or killing it.
            logger.debug(
                "executable image unreadable for pid=%d; identity unconfirmed",
                pid,
            )
            return False
        return "python" in image.lower()
    cmdline = pid_cmdline(pid)
    if cmdline is None:
        # `pid_cmdline` logged why it could not read. Same rule: an
        # unreadable identity is unconfirmed, never trusted on liveness.
        logger.debug("cmdline unreadable for pid=%d; identity unconfirmed", pid)
        return False
    return "vaultspec_rag" in cmdline


# Re-exported from the shared heartbeat contract so this module keeps its
# existing name for importers. The CLI still never imports ``server``.

# Post-signal drain bound before a forced kill. The short default serves
# callers that only need the process gone; an operator stop overrides it so the
# daemon can finish owner-authenticated discovery cleanup, which no other
# process is authorized to perform.
_DEFAULT_GRACEFUL_DRAIN_SECONDS = 2.0

# Per-probe budget for a single OS-inspection call inside the late-spawn
# cleanup. A psutil read (a process's create-time, or a full process-table
# scan reading each cmdline) can stall on Windows for a protected or wedged
# process, and the enclosing deadline loop cannot interrupt a call already
# blocked mid-iteration - only a bound on the call itself can. Kept well under
# the whole-cleanup timeout so a healthy probe always completes within it.
_PROBE_BUDGET_SECONDS = 1.0

#: How often the main thread wakes while a blocking call runs elsewhere. Small
#: enough that an interrupt is serviced well inside the eye's notice, large
#: enough that idling costs one syscall per tick.
_INTERRUPT_WAKE_SECONDS = 0.05


def _call_interruptibly[T](
    work: Callable[[], T],
    *,
    sleep: Callable[[float], None] | None = None,
) -> T:
    """Run *work* on a worker thread, keeping the main thread interruptible.

    An interrupt only becomes ``KeyboardInterrupt`` at an interpreter check, and
    a thread parked in a blocking socket read reaches none of them: run a
    network call on the main thread and the operator's Ctrl+C is dead for the
    request's entire timeout, however long the service takes to answer.
    ``time.sleep`` *is* woken by an interrupt on every platform, so the main
    thread waits in short sleeps while the call runs elsewhere.

    A timed ``Event.wait`` would reintroduce the defect - on Windows it parks
    the caller in a lock acquire that no interrupt can wake - so the wait is
    deliberately a sleep loop over a non-blocking ``is_set``.

    Callers must only pass read-only work: the worker is a daemon thread, so
    abandoning one in flight neither delays process exit nor leaves anything
    modified.

    *sleep* exists so a caller can drive the wait; it defaults to the real one.
    """
    wait = sleep if sleep is not None else time.sleep
    outcome: T | None = None
    # Anything the worker raises is carried back to the caller rather than left
    # to the thread excepthook, which would turn a failed call into an
    # indistinguishable "no result".
    failure: BaseException | None = None
    done = threading.Event()

    def run() -> None:
        nonlocal outcome, failure
        try:
            outcome = work()
        except BaseException as exc:
            failure = exc
        finally:
            done.set()

    threading.Thread(target=run, name="cli-interruptible-call", daemon=True).start()
    while not done.is_set():
        wait(_INTERRUPT_WAKE_SECONDS)
    if failure is not None:
        raise failure
    # No exception means run() reached `outcome = work()` before done.set(),
    # so outcome holds a real T even though the checker only sees the
    # closure-assigned `T | None` declared above.
    return cast("T", outcome)


class _ServiceChildEnvOptions(TypedDict, total=False):
    watch: bool | None
    watch_debounce_ms: int | None
    watch_cooldown_s: float | None
    qdrant: bool | None
    local_only: bool | None
    preprocess_mode: Literal["off"] | None
    prewarm: bool | None
    root: Path | None


@dataclass(frozen=True, slots=True)
class _ServiceChildEnvRequest:
    watch: bool | None = None
    watch_debounce_ms: int | None = None
    watch_cooldown_s: float | None = None
    qdrant: bool | None = None
    local_only: bool | None = None
    preprocess_mode: Literal["off"] | None = None
    prewarm: bool | None = None
    root: Path | None = None


#: Variables that aim an interpreter at a particular installation: a module
#: search path, an installation prefix, and a startup file this process's own
#: environment set up. A daemon running from another interpreter that read
#: them would import out of this environment - a checkout, or a release that
#: was never judged able to serve - while reporting the environment it was
#: started from. They are this process's to use and not the daemon's to
#: inherit, so a spawn into any other interpreter drops them.
_INTERPRETER_SCOPED_VARIABLES: Final = ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP")


def _is_foreign_interpreter(interpreter: str | None) -> bool:
    """Whether *interpreter* is an installation other than this process's own."""

    def identity(path: str) -> str:
        return os.path.normcase(os.path.realpath(path))

    return interpreter is not None and identity(interpreter) != identity(sys.executable)


def _build_service_child_env(
    request: _ServiceChildEnvRequest, *, interpreter: str | None = None
) -> dict[str, str]:
    """Build the environment for the detached daemon process.

    *interpreter* is the one the daemon will run from, or ``None`` for this
    process's own. Naming another one drops the variables that would point it
    back at this installation.

    The daemon inherits configuration only through the environment (it
    parses no argv beyond ``--port``), which is also why the credentials it
    may need are resolved HERE and assigned into that environment. The daemon
    serves every root at once, so it must never open a workspace's own ``.env``
    itself; this process has one resolved workspace and is the only one
    entitled to read it. A key the session already exported is inherited
    unchanged, and assigning the resolved value over it is a no-op.

    Watcher flags passed to
    ``service start`` are translated into ``VAULTSPEC_RAG_WATCH*`` here,
    the qdrant server-mode flag into ``VAULTSPEC_RAG_QDRANT_SERVER``, the
    local-only opt-out into ``VAULTSPEC_RAG_LOCAL_ONLY`` so the daemon's
    ``effective_server_mode()`` resolves the on-disk store, and the
    preprocess kill switch into the env var the daemon's ``preprocess_mode``
    property reads. A flag left unset (``None``) is not written, so an
    operator-set env var of the same name survives untouched.

    Args:
        watch: Tri-state watcher toggle; ``None`` leaves it unset.
        watch_debounce_ms: Debounce override in ms; ``None`` leaves it unset.
        watch_cooldown_s: Cooldown override in s; ``None`` leaves it unset.
        qdrant: Tri-state qdrant server-mode toggle; ``None`` leaves it
            unset.
        local_only: Tri-state local-backend opt-out; ``None`` leaves it
            unset so an operator-set ``VAULTSPEC_RAG_LOCAL_ONLY`` survives.
        preprocess_mode: ``"off"`` forwards ``VAULTSPEC_RAG_PREPROCESS=off``.
        prewarm: Whether the daemon loads its models before it reports
            ready; ``None`` leaves the configured choice in force.
            ``None`` leaves it unset so an operator-set preprocess env
            survives.
        root: The workspace this command line resolved, whose ``.env`` may
            supply a credential under the framework's gate. ``None`` resolves
            nothing, leaving the inherited environment as the only source.

    Returns:
        The child-process environment mapping.
    """
    watch, watch_debounce_ms, watch_cooldown_s, qdrant, local_only, preprocess_mode = (
        request.watch,
        request.watch_debounce_ms,
        request.watch_cooldown_s,
        request.qdrant,
        request.local_only,
        request.preprocess_mode,
    )
    # Strip every name that could pin a root - this package's own and the
    # framework name behind it, which the same chain reads. The HTTP service
    # is multi-tenant and must not fall back to a baked-in project: leaving
    # either one in would answer one root's question about another.
    # Case-insensitive compare: Windows os.environ stores original case
    # but is case-insensitive for lookups.
    _excluded = {EnvVar.RAG_ROOT.value.upper(), VAULTSPEC_TARGET_DIR.env_name.upper()}
    if _is_foreign_interpreter(interpreter):
        _excluded |= {name.upper() for name in _INTERPRETER_SCOPED_VARIABLES}
    inherited = child_environment(*credential_assignments(request.root))
    env = {k: v for k, v in inherited.items() if k.upper() not in _excluded}
    if watch is not None:
        env[EnvVar.WATCH_ENABLED.value] = "1" if watch else "0"
    if watch_debounce_ms is not None:
        env[EnvVar.WATCH_DEBOUNCE_MS.value] = str(watch_debounce_ms)
    if watch_cooldown_s is not None:
        env[EnvVar.WATCH_COOLDOWN_S.value] = str(watch_cooldown_s)
    if qdrant is not None:
        env[EnvVar.QDRANT_SERVER.value] = "1" if qdrant else "0"
    if local_only is not None:
        env[EnvVar.LOCAL_ONLY.value] = "1" if local_only else "0"
    if preprocess_mode == "off":
        env[EnvVar.PREPROCESS.value] = "off"
    if request.prewarm is not None:
        env[EnvVar.SERVICE_PREWARM.value] = "1" if request.prewarm else "0"
    _anchor_relative_directories(env)
    return env


#: Variables that name a directory, and whose reader takes a relative value
#: against its own working directory. The data directory, the on-disk store
#: directory and the log file are not among them: each is relative to a root
#: or to the status directory by definition, wherever the reader runs.
_DIRECTORY_VARIABLES: Final = (
    EnvVar.STATUS_DIR,
    EnvVar.QDRANT_STORAGE_DIR,
    EnvVar.HF_HOME,
    EnvVar.HF_HUB_CACHE,
    EnvVar.UV_CACHE_DIR,
    EnvVar.UV_TOOL_DIR,
    EnvVar.TEMP,
    EnvVar.TMP,
    EnvVar.TMPDIR,
)


def _anchor_relative_directories(env: dict[str, str]) -> None:
    """Rewrite each relative directory setting in *env* to the path it names here.

    The service does not run in the directory it was started from. A setting
    given as a relative path means a place under that directory to the command
    starting the service, and would mean a different place to the service:
    the two would then disagree about where the service's own discovery file
    is, and the start would wait for one that is never written where it is
    looking. Made absolute here, the value means one place to both.

    A value led by ``~`` is left alone; its reader expands it against the
    home directory, which is the same for both.
    """
    names = {variable.value.upper() for variable in _DIRECTORY_VARIABLES}
    for name, value in list(env.items()):
        relative = value.strip() and not value.startswith("~")
        if name.upper() in names and relative and not os.path.isabs(value):
            env[name] = os.path.abspath(value)


def _service_working_directory() -> Path:
    """Return the directory the resident service runs in.

    The managed status directory, as an absolute path, and never the
    directory the start was typed in. A process resolves bare program names
    and relative paths against its working directory, and reads a project's
    private settings store from it, so a service left in a project checkout
    takes all three from whichever checkout it happened to be started in. On
    Windows it also holds that directory open, so the checkout cannot be
    renamed or removed while the service runs.
    """
    from ..config._settings import managed_status_dir

    directory = managed_status_dir().resolve()
    # The start has normally created it for the log. A spawn into a directory
    # that is not there fails as a refused detach, which names the wrong cause.
    directory.mkdir(parents=True, exist_ok=True)
    return directory


# The flag VALUES are Win32 API facts held once in .._win32. What belongs here
# is the daemon spawn's POLICY: break away from the launching shell's Job
# Object so the daemon survives the shell, and fall back to a console-detached
# spawn when a restricted Job Object denies breakaway. Naming both combinations
# is what lets a test assert the policy the spawn actually uses.
WIN_DAEMON_SPAWN_FLAGS = (
    WIN_CREATE_NEW_PROCESS_GROUP | WIN_CREATE_NO_WINDOW | WIN_CREATE_BREAKAWAY_FROM_JOB
)
WIN_DAEMON_DETACHED_FLAGS = (
    WIN_CREATE_NEW_PROCESS_GROUP | WIN_CREATE_NO_WINDOW | WIN_DETACHED_PROCESS
)


def _resolve_daemon_interpreter() -> str:
    """Return the venv interpreter path for spawning the daemon.

    Uses ``sysconfig.get_path("scripts")`` to locate the venv Scripts/bin
    directory and returns the ``python.exe`` (win32) or ``python`` binary
    inside it.  Falls back to ``sys.executable`` when the venv scripts
    directory cannot be determined or the expected binary is absent — this
    keeps the spawn working in editable installs and bare-interpreter
    invocations at the cost of not guaranteeing the venv Python.

    Why not ``sys.executable`` directly: on Windows it can resolve to the
    system launcher rather than the project venv, so the daemon would run
    against whatever interpreter is first on PATH and inherit none of the
    venv's pinned, GPU-built dependencies.
    """
    scripts = sysconfig.get_path("scripts")
    if scripts:
        name = "python.exe" if sys.platform == "win32" else "python"
        candidate = Path(scripts) / name
        if candidate.exists():
            return str(candidate)
    return sys.executable


#: Lowercased image-name prefix every process that can carry the daemon's launch
#: witness runs under. The witness is a ``-m`` argv, so the image is whichever
#: interpreter `_resolve_daemon_interpreter` picked - the venv ``python``, the
#: base interpreter a Windows venv shim re-execs into, or ``sys.executable``.
#: All of them basename to ``python`` plus a version, suffix or capitalisation,
#: which `test_a_spawned_daemon_runs_under_an_image_the_scans_admit` holds to.
_LAUNCH_WITNESS_IMAGE_PREFIX = "python"


def _may_carry_launch_witness(name: object) -> bool:
    """Whether a process under image *name* could carry the launch witness.

    The witness both process scans look for is an argv subsequence, and reading
    a process's command line is the expensive part of a scan: psutil retries a
    Windows ``ERROR_PARTIAL_COPY`` for a full second before converting it to
    ``AccessDenied``, which is the right workaround for a process mid-startup
    and pure waste on one that is permanently protected. Four such processes -
    Credential Guard's isolated LSA, the isolated NGC host, and the WSL VM
    memory processes - put a sweep of a 546-process table at 4.2 seconds, of
    which 4.09 were those four. The same table costs 66ms once the image is
    asked first, because the image comes off the process snapshot rather than
    out of the target's own address space.

    The retry stays where it earns its keep: a daemon spawned microseconds ago
    runs under an interpreter image, so it still gets the full retried read.

    An UNREADABLE name is not a non-match. ``None`` from the scan means "could
    not tell", and a scan that skipped on it would convert a process it failed
    to describe into a process it had ruled out - the shape of quiet zero the
    reap must never produce. Those fall through to the command-line read and
    are answered by the witness itself.
    """
    if not isinstance(name, str):
        return True
    return Path(name).stem.lower().startswith(_LAUNCH_WITNESS_IMAGE_PREFIX)


class _ServiceSpawnOptions(_ServiceChildEnvOptions, total=False):
    timeout: float | None
    cleanup_timeout: float
    interpreter: str | None


@dataclass(frozen=True, slots=True)
class _ServiceSpawnRequest:
    port: int
    log_path: Path
    child_env: _ServiceChildEnvRequest
    timeout: float | None = None
    cleanup_timeout: float = 15.0
    #: The interpreter the daemon runs under. The caller names it because the
    #: environment that can serve is not always the one that launched: a start
    #: whose launcher cannot run the GPU-only service selects the managed
    #: runtime and hands its interpreter over here. Left out, the launching
    #: environment's own interpreter is used.
    interpreter: str | None = None


def _spawn_service(
    port: int,
    log_path: Path,
    **options: Unpack[_ServiceSpawnOptions],
) -> int:
    """Spawn the RAG service as a detached background process."""
    return _spawn_service_request(
        _ServiceSpawnRequest(
            port,
            log_path,
            _ServiceChildEnvRequest(
                watch=options.get("watch"),
                watch_debounce_ms=options.get("watch_debounce_ms"),
                watch_cooldown_s=options.get("watch_cooldown_s"),
                qdrant=options.get("qdrant"),
                local_only=options.get("local_only"),
                preprocess_mode=options.get("preprocess_mode"),
                prewarm=options.get("prewarm"),
                root=options.get("root"),
            ),
            options.get("timeout"),
            float(options.get("cleanup_timeout", 15.0)),
            options.get("interpreter"),
        )
    )


def _service_launch_command(
    interpreter: str, port: int, launch_token: str
) -> list[str]:
    """Return the command line that starts the resident service on *port*.

    The service is started from wherever the operator happens to be, which is
    usually a project checkout, so it runs with that directory off its import
    path. The mode is inherited by the worker pools it creates, which is what
    keeps a checkout from handing code to an indexing worker either.

    The port and the launch token are how every later command finds this
    process again, so the shape here is the one the launch recognisers read.
    """
    return module_command(
        interpreter,
        SERVER_LAUNCH_MARKER[1],
        "--port",
        str(port),
        "--launch-token",
        launch_token,
    )


def _spawn_service_request(request: _ServiceSpawnRequest) -> int:
    """Spawn the RAG service as a detached background process.

    Args:
        port: TCP port for the HTTP server.
        log_path: File path for stdout/stderr redirection.
        watch: Optional watcher enable/disable forwarded to the daemon env.
        watch_debounce_ms: Optional debounce override forwarded to the env.
        watch_cooldown_s: Optional cooldown override forwarded to the env.
        qdrant: Optional qdrant server-mode toggle forwarded to the env.
        local_only: Optional local-backend opt-out forwarded to the env.
        preprocess_mode: Optional preprocess kill switch (``off``) forwarded
            to the env.

    Returns:
        PID of the spawned process.

    """

    port, log_path, timeout, cleanup_timeout = (
        request.port,
        request.log_path,
        request.timeout,
        request.cleanup_timeout,
    )
    deadline = time.monotonic() + timeout if timeout is not None else None
    launch_token = uuid.uuid4().hex
    if deadline is not None and deadline <= time.monotonic():
        raise TimeoutError("service spawn received no remaining startup budget")
    interpreter = request.interpreter or _resolve_daemon_interpreter()
    cmd = _service_launch_command(interpreter, port, launch_token)
    env = _build_service_child_env(request.child_env, interpreter=interpreter)
    working_directory = _service_working_directory()
    # Owner-only log, refusing a pre-planted symlink at the path where the
    # platform offers O_NOFOLLOW (local log-tamper / redirect hardening).
    _log_flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    log_fd = os.open(log_path, _log_flags, 0o600)
    try:
        if sys.platform == "win32":
            proc = _spawn_windows(cmd, env, log_fd, cwd=working_directory)
        else:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_fd,
                stderr=subprocess.STDOUT,
                env=env,
                cwd=working_directory,
                start_new_session=True,
            )
    finally:
        os.close(log_fd)  # child has the fd now (or the spawn failed)
    try:
        _retain_detached_launcher(proc)
    except BaseException as exc:
        cleanup_started = time.monotonic()
        try:
            cleanup_error = _cleanup_late_service_spawn(
                launcher_pid=proc.pid,
                launcher_start_time=pid_start_time(
                    proc.pid, timeout=_PROBE_BUDGET_SECONDS
                ),
                port=port,
                launch_token=launch_token,
                timeout=cleanup_timeout,
            )
        except Exception as cleanup_exc:
            cleanup_error = f"{type(cleanup_exc).__name__}: {cleanup_exc}"
        remaining = max(0.0, cleanup_timeout - (time.monotonic() - cleanup_started))
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            cleanup_error = (
                cleanup_error or "spawned launcher survived ownership failure"
            )
        if cleanup_error:
            exc.add_note(f"detached launcher ownership cleanup failed: {cleanup_error}")
        raise
    if deadline is not None and time.monotonic() >= deadline:
        launcher_start_time = pid_start_time(proc.pid, timeout=_PROBE_BUDGET_SECONDS)
        cleanup_error = _cleanup_late_service_spawn(
            launcher_pid=proc.pid,
            launcher_start_time=launcher_start_time,
            port=port,
            launch_token=launch_token,
            timeout=cleanup_timeout,
        )
        detail = f"; cleanup_error={cleanup_error}" if cleanup_error else ""
        raise TimeoutError(
            f"service spawn exceeded its {timeout:.3f}s remaining startup "
            f"budget{detail}"
        )
    return proc.pid


def _retain_detached_launcher(proc: subprocess.Popen[bytes]) -> threading.Thread:
    """Own and reap a detached launcher without delaying or terminating its daemon.

    Returning only its PID would discard a still-running Popen. The waiter keeps
    its real process handle until exit; being daemonic lets the launching CLI exit
    while the detached service continues under its existing platform policy.
    """
    waiter = threading.Thread(
        target=proc.wait, name="service-launcher-reaper", daemon=True
    )
    waiter.start()
    return waiter


def _discover_extra_late_candidates(
    candidates: dict[int, float],
    *,
    launcher_pid: int,
    port: int,
    launch_token: str,
    discovery_deadline: float,
) -> str:
    """Poll for late-launch witnesses until one besides the launcher appears.

    Mutates *candidates* in place with every witness found; returns the last
    discovery error observed (empty when the most recent poll found none).
    """
    last_error = ""
    while time.monotonic() < discovery_deadline:
        discovered, last_error = _discover_late_service_pids(
            port=port,
            launch_token=launch_token,
            budget=discovery_deadline - time.monotonic(),
        )
        candidates.update(discovered)
        if any(pid != launcher_pid for pid in candidates):
            break
        time.sleep(min(0.02, max(0.0, discovery_deadline - time.monotonic())))
    return last_error


def _terminate_known_candidates(
    candidates: dict[int, float],
    *,
    launcher_pid: int,
    deadline: float,
) -> None:
    """Terminate every candidate still matching its recorded start time."""
    for candidate in sorted(candidates, key=lambda pid: pid == launcher_pid):
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        if pid_matches_start_time(
            candidate, candidates[candidate], timeout=_PROBE_BUDGET_SECONDS
        ):
            # Arbitrary discovered pid, not a known process-group leader: a
            # Windows CTRL_BREAK to it is unsafe (see _terminate_pid).
            _terminate_pid(candidate, timeout=remaining, console_group_signal=False)


def _terminate_live_candidates(
    live: list[int],
    *,
    launcher_pid: int,
    deadline: float,
) -> None:
    """Terminate an already-filtered set of live pids, launcher last."""
    for candidate in sorted(live, key=lambda pid: pid == launcher_pid):
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        _terminate_pid(candidate, timeout=remaining, console_group_signal=False)


def _drain_late_service_candidates(
    candidates: dict[int, float],
    *,
    launcher_pid: int,
    port: int,
    launch_token: str,
    deadline: float,
) -> tuple[bool, str]:
    """Discover, filter to live, and terminate candidates until none remain.

    Returns ``(cleared, last_error)``: ``cleared`` is True once a poll finds
    no live candidate, mirroring the deadline loop's early success exit.
    """
    last_error = ""
    while time.monotonic() < deadline:
        discovered, last_error = _discover_late_service_pids(
            port=port,
            launch_token=launch_token,
            budget=deadline - time.monotonic(),
        )
        candidates.update(discovered)
        live = [
            pid
            for pid, start_time in candidates.items()
            if pid_matches_start_time(pid, start_time, timeout=_PROBE_BUDGET_SECONDS)
        ]
        if not live:
            return True, last_error
        _terminate_live_candidates(live, launcher_pid=launcher_pid, deadline=deadline)
        time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
    return False, last_error


def _cleanup_late_service_spawn(
    *,
    launcher_pid: int,
    launcher_start_time: float,
    port: int,
    launch_token: str,
    timeout: float,
) -> str:
    """Find and stop a late launcher, detached daemon, and witnessed Qdrant."""
    deadline = time.monotonic() + max(0.0, timeout)
    candidates: dict[int, float] = {}
    if launcher_start_time > 0.0:
        candidates[launcher_pid] = launcher_start_time

    discovery_deadline = min(
        deadline,
        time.monotonic() + min(2.0, max(0.0, timeout * 0.5)),
    )
    _discover_extra_late_candidates(
        candidates,
        launcher_pid=launcher_pid,
        port=port,
        launch_token=launch_token,
        discovery_deadline=discovery_deadline,
    )
    _terminate_known_candidates(
        candidates, launcher_pid=launcher_pid, deadline=deadline
    )

    cleared, last_error = _drain_late_service_candidates(
        candidates,
        launcher_pid=launcher_pid,
        port=port,
        launch_token=launch_token,
        deadline=deadline,
    )
    if cleared:
        return ""
    survivors = sorted(
        pid
        for pid, start_time in candidates.items()
        if pid_matches_start_time(pid, start_time, timeout=_PROBE_BUDGET_SECONDS)
    )
    if survivors:
        detail = f"late service processes survived: {survivors}; {last_error}"
        return detail.rstrip("; ")
    return last_error


def _discover_late_service_pids(
    *,
    port: int,
    launch_token: str,
    budget: float = _PROBE_BUDGET_SECONDS,
) -> tuple[dict[int, float], str]:
    """Discover exact late-launch members by their unguessable argv witness.

    ``budget`` is the caller's remaining deadline, and bounds the process-table
    scan so it can never outrun that deadline. A scan that exceeds it yields no
    candidates and a legible reason - the launcher itself is always handled
    through the known-candidate path, so a slow or stalled scan degrades extra
    discovery rather than blocking the cleanup.
    """
    candidates: dict[int, float] = {}
    status = read_service_status()
    status_pid = 0
    if (
        status is not None
        and status.get("port") == port
        and status.get("launch_token") == launch_token
    ):
        raw_pid = status.get("pid")
        if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
            status_pid = raw_pid
    # The process-table scan reads every process's cmdline, which can stall on
    # Windows for a protected or wedged process. Run it under the caller's
    # remaining budget on a daemon thread so a single stuck read cannot block
    # the cleanup past its deadline; a timed-out scan yields no candidates and a
    # legible reason, exactly as an errored scan does.
    scanned = bounded_call(
        lambda: _scan_witness_pids(port=port, launch_token=launch_token),
        timeout=max(0.0, budget),
        fallback=_SCAN_TIMED_OUT,
        label="late-spawn-scan",
    )
    if scanned == _SCAN_TIMED_OUT:
        return candidates, "late-service process scan exceeded its probe budget"
    if isinstance(scanned, str):
        return candidates, scanned
    candidates.update(scanned)
    if status_pid and status_pid not in candidates:
        return (
            candidates,
            "matching launch-token status pid did not carry the same "
            "launch-token command witness",
        )
    return candidates, ""


#: Sentinel distinguishing a scan that ran out of budget from one that
#: legitimately found no witnesses; never a real error string.
_SCAN_TIMED_OUT = "__late_spawn_scan_timed_out__"


def _scan_witness_pids(*, port: int, launch_token: str) -> dict[int, float] | str:
    """Return witness pids by argv, or an error string. Runs under a budget."""
    found: dict[int, float] = {}
    try:
        for info in iter_process_info(["pid", "name", "cmdline", "create_time"]):
            # Cheapest discriminator first, in cost order. The scan reads
            # attributes lazily: the image comes off the process snapshot, the
            # command line out of the target's own address space, and
            # `create_time` costs a full-system snapshot per process. Leading
            # with either of the last two would pay it for every process on the
            # machine instead of the handful carrying this launch token.
            if not _may_carry_launch_witness(info.get("name")):
                continue
            if not _is_service_command(
                info.get("cmdline"),
                port,
                launch_token=launch_token,
            ):
                continue
            created = info.get("create_time")
            if not isinstance(created, int | float) or created <= 0.0:
                continue
            raw_pid = info.get("pid")
            if isinstance(raw_pid, int) and not isinstance(raw_pid, bool):
                found[raw_pid] = float(created)
    except Exception as exc:
        return f"{exc.__class__.__name__}: {exc}"
    return found


def _is_service_command(
    raw_cmdline: object,
    port: int,
    *,
    launch_token: str | None,
) -> bool:
    """Return whether argv carries the resident launch port and optional nonce."""
    arguments = argv_of(raw_cmdline)
    return server_launch_port(arguments) == port and (
        not launch_token
        or server_launch_option(arguments, "--launch-token") == launch_token
    )


def _spawn_windows(
    cmd: list[str],
    env: dict[str, str],
    log_fd: int,
    *,
    cwd: Path,
) -> subprocess.Popen[bytes]:
    """Spawn the daemon on Windows, detaching it from the launching shell.

    The preferred path breaks the daemon out of the parent's Job Object with
    ``CREATE_BREAKAWAY_FROM_JOB`` so it survives the launching shell's exit.
    When the parent Job Object denies breakaway (common in terminal emulators,
    VS Code integrated terminals, and CI), this attempts a
    console-detached spawn (``DETACHED_PROCESS`` + a new process group) as a
    best-effort survival path. If that too is refused, it raises
    :class:`DaemonBreakawayError` rather than silently spawning a daemon bound
    to the shell's Job Object - the previous behaviour, which produced the
    flapping daemon of issue #204 (it died minutes later when the shell closed).
    """
    try:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fd,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=cwd,
            creationflags=WIN_DAEMON_SPAWN_FLAGS,
        )
    except OSError as breakaway_exc:
        logger.warning(
            "CREATE_BREAKAWAY_FROM_JOB denied by parent Job Object (%s); "
            "attempting a console-detached spawn so the daemon is not "
            "bound to the launching shell",
            breakaway_exc,
        )

    try:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fd,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=cwd,
            creationflags=WIN_DAEMON_DETACHED_FLAGS,
        )
    except OSError as detached_exc:
        # Neither breakaway nor console detachment is permitted. Spawning
        # without them would leave the daemon a member of the parent shell's
        # Job Object, doomed to die when the shell exits. Fail loudly so the
        # operator can start the daemon from an environment that permits it
        # (or via a service manager) instead of seeing a daemon that flaps.
        raise DaemonBreakawayError(
            "Could not detach the background service from the launching shell: "
            "the parent Job Object denied both CREATE_BREAKAWAY_FROM_JOB and a "
            "console-detached spawn. A daemon started here would be killed when "
            "this shell exits. Start the service from a plain console or a "
            "service manager that permits process breakaway."
        ) from detached_exc


def _terminate_pid(
    pid: int,
    timeout: float = 4.0,
    *,
    graceful_drain: float = _DEFAULT_GRACEFUL_DRAIN_SECONDS,
    console_group_signal: bool = True,
    expected_start_time: float | None = None,
) -> TerminationResult:
    """Send a termination signal to a process.

    On Windows sends ``CTRL_BREAK_EVENT`` for graceful uvicorn
    shutdown, then force-kills if the process survives. On Unix
    sends ``SIGTERM``, falling back to ``SIGKILL``. Before signalling,
    captures any Qdrant child whose managed identity is pinned to this
    exact service-process incarnation. If forced daemon termination
    bypasses lifespan cleanup, the validated child is reaped explicitly;
    unrelated, attached, stale, or unverifiable Qdrant processes are never
    targeted.

    Args:
        pid: Process ID to terminate.
        timeout: Whole termination budget, including child validation,
            graceful service drain, escalation, and owned-Qdrant reap.
        graceful_drain: Upper bound on the post-signal wait before escalating
            to a forced kill. Only the daemon itself holds the machine-lock
            lease that authorizes deleting the machine discovery pointer, so a
            forced kill necessarily orphans that view. An operator-driven stop
            therefore passes a drain budget large enough for the lifespan
            ``finally`` to complete its owner cleanup; callers that only need
            the process gone keep the short default.
        console_group_signal: Whether a Windows ``CTRL_BREAK_EVENT`` is a
            legitimate graceful signal for *pid*. True only when the caller
            knows *pid* is a daemon it spawned with ``CREATE_NEW_PROCESS_GROUP``
            (the operator-driven stop). It MUST be False for an arbitrary
            discovered pid - a late-spawn cleanup target has no known process
            group, and ``GenerateConsoleCtrlEvent`` addressed to a pid that is
            not a group leader is undefined on Windows: it can block the caller
            or deliver the break to the caller's own console group instead. When
            False, Windows goes straight to a pid-targeted ``TerminateProcess``.
        expected_start_time: When supplied, refuse to signal a different
            process incarnation that has reused the witnessed PID.

    Returns:
        A ``TerminationResult`` recording whether the target is still alive
        once the budget is spent, and whether the OS refused permission to
        signal it. Callers MUST branch on it: reporting a stop that left the
        service running as success strands a listening daemon and breaks the
        next start.

    """

    deadline = time.monotonic() + max(0.0, timeout)
    qdrant_identity = _owned_qdrant_identity(pid, deadline=deadline)
    if expected_start_time is not None and not pid_matches_start_time(
        pid, expected_start_time, timeout=max(0.0, deadline - time.monotonic())
    ):
        return TerminationResult(alive=not pid_terminated(pid), signal_denied=False)
    if sys.platform == "win32":
        if console_group_signal:
            denied = send_signal(pid, signal.CTRL_BREAK_EVENT)
        else:
            # TerminateProcess: targets this exact pid, never a console
            # group, so a stray with no known process group cannot block
            # the caller or signal it by accident.
            denied = send_signal(pid, signal.SIGTERM)
    else:
        denied = send_signal(pid, signal.SIGTERM)
    # Allow graceful drain before force-killing. On POSIX this CLI is normally
    # the daemon's parent, so reap an exited child promptly instead of treating
    # its zombie record as a live process that still needs SIGKILL.
    remaining = max(0.0, deadline - time.monotonic())
    graceful_wait = min(graceful_drain, remaining / 2.0)
    if wait_for_exit(pid, timeout=graceful_wait):
        _reap_owned_qdrant(qdrant_identity, deadline=deadline)
        return TerminationResult(alive=False, signal_denied=False)
    if not pid_terminated(pid):
        if expected_start_time is not None and not pid_matches_start_time(
            pid, expected_start_time, timeout=max(0.0, deadline - time.monotonic())
        ):
            return TerminationResult(alive=True, signal_denied=False)
        if sys.platform == "win32":
            escalation = signal.SIGTERM  # TerminateProcess on Windows
        else:
            escalation = signal.SIGKILL
        # The escalation is the signal that decides the outcome, so its
        # refusal is the one worth reporting even when the graceful attempt
        # failed for an unrelated reason (a console event that could never
        # reach a detached daemon).
        denied = send_signal(pid, escalation) or denied
        wait_for_exit(
            pid,
            timeout=max(0.0, deadline - time.monotonic()),
        )
    _reap_owned_qdrant(qdrant_identity, deadline=deadline)
    alive = not pid_terminated(pid)
    return TerminationResult(alive=alive, signal_denied=denied and alive)


def _owned_qdrant_identity(
    service_pid: int,
    *,
    deadline: float,
) -> QdrantIdentity | None:
    """Capture the exact validated managed child owned by this service."""
    from pathlib import Path

    from ..config._settings import get_config
    from ..qdrant_runtime._constants import QDRANT_SERVER_VERSION
    from ..qdrant_runtime._resolve import (
        probe_qdrant_endpoint,
        read_qdrant_identity,
    )

    identity = read_qdrant_identity()
    if identity is None or not _is_owned_qdrant_identity(
        identity,
        _QdrantValidationContext(
            service_pid=service_pid,
            deadline=deadline,
            expected_storage=Path(str(get_config().qdrant_storage_dir))
            .expanduser()
            .resolve(),
            expected_version=QDRANT_SERVER_VERSION,
            probe=probe_qdrant_endpoint,
        ),
    ):
        return None
    return identity


@dataclass(frozen=True, slots=True)
class _QdrantValidationContext:
    """External facts required to validate one recorded Qdrant identity."""

    service_pid: int
    deadline: float
    expected_storage: Path
    expected_version: str
    probe: Callable[..., object]


def _is_owned_qdrant_identity(
    identity: QdrantIdentity,
    context: _QdrantValidationContext,
) -> bool:
    """Verify every immutable ownership witness before a Qdrant reap."""
    recorded_storage = Path(identity.storage_path).expanduser().resolve()
    remaining = context.deadline - time.monotonic()
    identity_matches = (
        identity.owner_pid == context.service_pid
        and identity.owner_start_time > 0.0
        and identity.qdrant_pid > 0
        and identity.qdrant_start_time > 0.0
        and recorded_storage == context.expected_storage
        and identity.version == context.expected_version
    )
    if (
        not identity_matches
        or remaining <= 0
        or not pid_matches_start_time(
            identity.owner_pid, identity.owner_start_time, timeout=remaining
        )
    ):
        return False
    return _qdrant_process_is_live(
        identity,
        deadline=context.deadline,
        expected_version=context.expected_version,
        probe=context.probe,
    )


def _qdrant_process_is_live(
    identity: QdrantIdentity,
    *,
    deadline: float,
    expected_version: str,
    probe: Callable[..., object],
) -> bool:
    """Verify Qdrant's exact PID, listener, and protocol incarnation."""
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not pid_matches_start_time(
        identity.qdrant_pid, identity.qdrant_start_time, timeout=remaining
    ):
        return False
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not pid_image_matches(
        identity.qdrant_pid, "qdrant", timeout=remaining
    ):
        return False
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not pid_listens_on_loopback_port(
        identity.qdrant_pid, identity.http_port, timeout=remaining
    ):
        return False
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    result = probe(identity.http_port, timeout=max(0.001, min(2.0, remaining / 2.0)))
    return bool(getattr(result, "ready", False)) and (
        getattr(result, "version", None) == expected_version
    )


def _reap_owned_qdrant(
    identity: QdrantIdentity | None,
    *,
    deadline: float,
) -> None:
    """Revalidate and reap the same previously captured Qdrant incarnation."""
    if identity is None or not pid_alive(identity.qdrant_pid):
        return
    from pathlib import Path

    from ..config._settings import get_config
    from ..qdrant_runtime._constants import QDRANT_SERVER_VERSION
    from ..qdrant_runtime._resolve import (
        probe_qdrant_endpoint,
        read_qdrant_identity,
        reap_qdrant_orphan,
    )

    qdrant_pid = identity.qdrant_pid
    current = read_qdrant_identity()
    expected_storage = Path(str(get_config().qdrant_storage_dir)).expanduser().resolve()
    recorded_storage = Path(identity.storage_path).expanduser().resolve()
    if (
        current != identity
        or identity.qdrant_start_time <= 0.0
        or recorded_storage != expected_storage
        or identity.version != QDRANT_SERVER_VERSION
    ):
        return
    if not _qdrant_process_is_live(
        identity,
        deadline=deadline,
        expected_version=QDRANT_SERVER_VERSION,
        probe=probe_qdrant_endpoint,
    ):
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return
    if not reap_qdrant_orphan(
        qdrant_pid,
        wait_seconds=remaining,
        expected_start_time=identity.qdrant_start_time,
    ):
        logger.warning(
            "validated service-owned qdrant pid %d survived forced service stop",
            qdrant_pid,
        )
