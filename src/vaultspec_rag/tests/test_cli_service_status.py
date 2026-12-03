"""CLI coverage for the service daemon status helpers and summaries."""

from __future__ import annotations

import http.server
import json
import sys
import threading
import time
from typing import TYPE_CHECKING, cast

import pytest

from ..cli._cli_format import NOT_REPORTED
from ..config._types import EnvVar
from ..operator_state._service import ServiceLifecycle
from ..serviceclient._transport import _try_http_health
from ._cli_helpers import (
    _assert_default_status_summary,
    _assert_verbose_status_summary,
    _find_free_port,
    _is_our_service,
    _isolated_status_dir,
    _label_values,
    _live_status_service,
    _plain_lines,
    _serving,
    _status_contract_server,
    _write_service_status,
    app,
    process_the_identity_check_recognises,
    read_service_status,
    runner,
)
from ._http_stubs import QuietHandler

if TYPE_CHECKING:
    from pathlib import Path

    from starlette.requests import Request


pytestmark = [pytest.mark.unit]


def _idle_jobs_payload() -> dict[str, object]:
    """The jobs report of a service with no history and nothing running."""
    return {
        "ok": True,
        "jobs": [],
        "total": 0,
        "returned": 0,
        "summary": {"running": 0, "phases": {}},
    }


def _ready_health_payload() -> dict[str, object]:
    """A minimal healthy report, for tests whose subject is not the health."""
    return {
        "status": "ready",
        "models_loaded": True,
        "project_count": 1,
        "backend_capabilities": {
            "same_project_search_strategy": "serialized",
            "cross_project_search_strategy": "parallel",
            "local_storage_process_model": "exclusive",
        },
    }


@pytest.mark.parametrize("explicit_port", [False, True])
def test_server_status_reuses_one_authenticated_health_observation(
    isolated_status_dir: Path, monkeypatch: pytest.MonkeyPatch, explicit_port: bool
) -> None:
    from ..server import _main
    from ._production_service import production_service
    from .conftest import managed_env

    health = _main.health_handler
    health_requests = 0

    async def observe_health(request: Request) -> object:
        nonlocal health_requests
        health_requests += 1
        return await health(request)

    monkeypatch.setattr(_main, "health_handler", observe_health)
    monkeypatch.setattr(
        "vaultspec_rag._gpu_admission.device_load_reading", lambda: None
    )
    monkeypatch.setattr(
        "vaultspec_rag.memory_probe.cuda_pressure", lambda: (None, None, None)
    )
    with (
        managed_env(
            **{
                EnvVar.LOCAL_ONLY.value: "1",
                EnvVar.QDRANT_URL.value: None,
                EnvVar.SERVICE_PREWARM.value: "0",
            }
        ),
        production_service(isolated_status_dir) as service,
    ):
        args = ["server", "status", "--json"]
        if explicit_port:
            args.extend(["--port", str(service.port)])
        for expected_requests in (1, 2):
            result = runner.invoke(app, args)
            assert result.exit_code == 0, result.output
            payload = json.loads(result.output)["data"]
            assert payload["pid_matches_service"] is True
            assert payload["service_token_match"] is True
            # A second wire probe can observe another daemon generation.
            assert health_requests == expected_requests


class TestServiceDaemonHelpers:
    """Tests for the service daemon helper functions."""

    def test_is_our_service_live_process_running_the_package(self):
        """A live process carrying the daemon's witness is recognized as ours.

        The witness is what the fallback check reads when no health token can
        be round-tripped, and it differs by platform: the executable image on
        Windows, the command line elsewhere. A process running this package
        under a python interpreter satisfies both, which is what makes this the
        positive case against the dead, zero, and negative pids below.
        """
        with process_the_identity_check_recognises() as pid:
            assert _is_our_service(pid) is True

    def test_is_our_service_dead_pid(self):
        """A dead PID should return False."""
        assert _is_our_service(99999999) is False

    def test_is_our_service_rejects_a_live_foreign_process(self):
        """A live pid carrying no daemon witness is never adopted as ours.

        The pid is real and alive for the whole check, so a positive answer
        here would authorise attaching to or terminating a process that is
        not the daemon - the recycled-pid adoption this check exists to
        refuse. The child is deliberately not a Python interpreter, because
        the Windows fallback keys on the interpreter image.
        """
        import subprocess

        argv = (
            ["ping", "-n", "60", "127.0.0.1"]
            if sys.platform == "win32"
            else ["sleep", "60"]
        )
        child = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            assert _is_our_service(child.pid) is False
        finally:
            child.kill()
            child.wait(timeout=10)

    def test_pid_cmdline_reads_a_live_child_argv_on_every_platform(self):
        """The command-line witness is readable wherever the daemon can run.

        The previous probe parsed procfs directly, so every non-Linux POSIX
        host answered unknown and the identity fallback had nothing to read.
        The probe must recover a distinctive token from a real child's argv
        on whichever platform this suite runs.

        The witness is polled to a deadline rather than read once. ``Popen``
        returns as soon as the child exists, which is before it has execed,
        and the probe answers ``""`` for a process observed in that window -
        a real answer about a real state, not unknown. Reading once races the
        exec, and under a loaded parallel run it loses: this failed on three
        platforms at once as ``assert 'cmdline-witness-e5b1' in ''``.
        """
        import subprocess

        from .._process_probe import pid_cmdline

        token = "cmdline-witness-e5b1"
        child = subprocess.Popen(
            [sys.executable, "-c", f"# {token}\nimport time; time.sleep(60)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 30.0
            cmdline = pid_cmdline(child.pid)
            while (cmdline is None or token not in cmdline) and (
                time.monotonic() < deadline
            ):
                time.sleep(0.05)
                cmdline = pid_cmdline(child.pid)
            assert cmdline is not None
            assert token in cmdline
        finally:
            child.kill()
            child.wait(timeout=10)

    def test_is_our_service_never_adopts_an_uninspectable_live_pid(self):
        """A live pid whose identity cannot be read is unconfirmed, not ours.

        Windows pid 4 is the kernel's System process: alive on every boot,
        image unreadable from user mode by design. POSIX pid 1 is init or
        launchd: alive on every boot, owned by root, and never this package.
        Neither is ever the daemon, so a True here is the confident answer
        derived from an unconfirmable observation this check must not give.
        """
        target = 4 if sys.platform == "win32" else 1
        assert _is_our_service(target) is False

    def test_is_our_service_zero(self):
        """PID 0 should return False."""
        assert _is_our_service(0) is False

    def test_is_our_service_negative(self):
        """Negative PIDs should return False."""
        assert _is_our_service(-1) is False

    def test_write_read_status_roundtrip(self, tmp_path: Path):
        """Write and read back should produce the same pid/port."""
        with _isolated_status_dir(tmp_path):
            _write_service_status(pid=12345, port=9999)
            data = read_service_status()
            assert data is not None
            assert data["pid"] == 12345
            assert data["port"] == 9999
            assert "started_at" in data

    def test_write_creates_valid_json(self, tmp_path: Path):
        """Status file must be valid JSON with expected keys."""
        with _isolated_status_dir(tmp_path):
            _write_service_status(pid=42, port=8766)
            import json

            sf = tmp_path / "service.json"
            data = cast("dict[str, object]", json.loads(sf.read_text(encoding="utf-8")))
            assert set(data.keys()) == {
                "schema",
                "version",
                "pid",
                "port",
                "started_at",
                "package_version",
            }

    def test_read_status_missing_file(self, tmp_path: Path):
        """Reading a nonexistent file should return None."""
        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()
        with _isolated_status_dir(empty_dir):
            assert read_service_status() is None

    def test_read_status_invalid_json(self, tmp_path: Path):
        """Invalid JSON in status file should return None."""
        sf = tmp_path / "service.json"
        sf.write_text("not json", encoding="utf-8")
        with _isolated_status_dir(tmp_path):
            assert read_service_status() is None

    def test_read_status_missing_pid_key(self, tmp_path: Path):
        """Status JSON without a pid key should return None."""
        sf = tmp_path / "service.json"
        sf.write_text('{"port": 8766}', encoding="utf-8")
        with _isolated_status_dir(tmp_path):
            assert read_service_status() is None

    def test_service_stop_stale_pid(self, tmp_path: Path):
        """service_stop with a dead PID cleans up the status file."""
        with _isolated_status_dir(tmp_path):
            _write_service_status(pid=99999999, port=8766)
            sf = tmp_path / "service.json"
            assert sf.exists()

            result = runner.invoke(app, ["server", "stop"])
            assert result.exit_code == 0
            out = result.output.lower()
            assert "no longer running" in out or "cleaned" in out
            assert "recorded process 99999999 is no longer running" in out
            assert "pid:" not in out
            assert not sf.exists()

    def test_service_status_stale_pid(self, tmp_path: Path):
        """service_status with a dead PID exits 4 and cleans the file.

        Divergent/crashed states exit 4 so scripts can branch on
        "known-bad" without parsing prose.
        """
        with _isolated_status_dir(tmp_path):
            _write_service_status(pid=99999999, port=8766)
            sf = tmp_path / "service.json"
            assert sf.exists()

            result = runner.invoke(app, ["server", "status"])
            assert result.exit_code == 4
            lower = result.output.lower()
            assert "crashed" in lower or "stale" in lower
            assert not sf.exists()

    def test_service_status_stale_pid_verbose_uses_condition_language(
        self, tmp_path: Path
    ):
        with _isolated_status_dir(tmp_path):
            _write_service_status(pid=99999999, port=8766)

            result = runner.invoke(app, ["server", "status", "--verbose"])

            assert result.exit_code == 4
            assert "Process: not running" in result.output
            assert (
                "Process check: not verified because the process is not running"
                in result.output
            )
            assert "Network: not accepting connections" in result.output
            assert "Service process:" not in result.output
            assert "not checked" not in result.output

    def test_health_probe_nonlistening_port(self):
        """Health probe on a port with no listener should return None."""
        assert _try_http_health(1) is None

    def test_health_probe_non_json_response(self):
        """Health probe returns None when server sends non-JSON."""

        body = b"not json at all"

        class _GarbageHandler(QuietHandler):
            def do_GET(self):
                # The length header is what makes this a test of an unparseable
                # answer rather than of an absent one: without it the client
                # reads until the peer closes, so the probe times out and
                # returns for that reason instead of on the body.
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.HTTPServer(("127.0.0.1", 0), _GarbageHandler)
        port = server.server_address[1]
        # Keep serving rather than handling one request: the probe opens a
        # reachability connection before the request it actually reads, so a
        # one-shot server answers the connection and leaves nothing to answer
        # the GET - which times out and returns for a reason this test does
        # not name.
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            result = _try_http_health(port)
            assert result is None
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=5)

    def test_service_status_default_human_output_is_plain_summary(self, tmp_path: Path):
        """service status renders the plain operator summary by default."""
        with _live_status_service(
            tmp_path,
            _status_contract_server(tmp_path),
        ) as port:
            result = runner.invoke(app, ["server", "status"])

            assert result.exit_code == 0
            _assert_default_status_summary(result.output, port)

            verbose = runner.invoke(app, ["server", "status", "--verbose"])
            assert verbose.exit_code == 0
            _assert_verbose_status_summary(verbose.output, port)
            assert "Service record:" not in verbose.output
            assert "Service process:" not in verbose.output
            assert "Service identity:" not in verbose.output
            assert "Identity check: not checked" not in verbose.output
            assert "Started: 2026-" not in verbose.output

    def test_service_status_lists_multiple_active_jobs(self, tmp_path: Path):
        with _live_status_service(
            tmp_path,
            _status_contract_server(tmp_path, extra_running_job=True),
        ):
            result = runner.invoke(app, ["server", "status"])

            assert result.exit_code == 0, result.output
            assert "Busy: processing 2 jobs" in result.output
            assert "Queue: nothing waiting; 2 active jobs" in result.output
            assert "Active jobs:" in result.output
            active_rows = [
                line for line in result.output.splitlines() if line.startswith("  * ")
            ]
            assert len(active_rows) == 2
            assert active_rows[0].startswith("  * vault index update for other-project")
            assert "index documents 5 of 9" in active_rows[0]
            assert active_rows[1].startswith(
                "  * code index refresh for feature-server-supervision"
            )
            assert "embedding source code sections 7 of 20" in active_rows[1]
            assert all(row.count("no progress for") <= 1 for row in active_rows)
            assert "Current job:" not in result.output

    def test_service_status_summary_reports_failed_jobs(self, tmp_path: Path):
        with _live_status_service(
            tmp_path,
            _status_contract_server(tmp_path, failed_jobs=2),
        ):
            result = runner.invoke(app, ["server", "status"])

            assert result.exit_code == 0, result.output
            labels = _label_values(result.output)
            assert (
                labels["Processed jobs"] == "2 finished, 1 active, 0 waiting, 2 failed"
            )
            assert "recent jobs" not in result.output
            assert "Jobs:" not in result.output

    def test_service_status_omits_missing_current_job_project(self, tmp_path: Path):
        with _live_status_service(
            tmp_path,
            _status_contract_server(tmp_path, omit_project=True),
        ):
            result = runner.invoke(app, ["server", "status"])

            assert result.exit_code == 0, result.output
            lines = _plain_lines(result.output)
            assert "Current job:" in lines
            assert "Operation: code index operation" in lines
            assert not any(line.startswith("Project:") for line in lines)
            assert "project not reported" not in result.output
            assert "project unknown" not in result.output

    def test_service_status_missing_start_times_use_reported_absence_language(
        self, tmp_path: Path
    ):
        with _live_status_service(
            tmp_path,
            _status_contract_server(tmp_path, omit_job_started_at=True),
            drop=("started_at",),
        ):
            result = runner.invoke(app, ["server", "status", "--verbose"])

            assert result.exit_code == 0, result.output
            labels = _label_values(result.output)
            assert labels["Started"] == "not reported by local record"
            assert labels["Runtime"] == "not reported by service"
            assert "unknown" not in result.output.lower()

    def _service_status_current_job_output(
        self,
        tmp_path: Path,
        *,
        last_progress_age_seconds: float,
    ) -> str:
        with _live_status_service(
            tmp_path,
            _status_contract_server(
                tmp_path,
                last_progress_age_seconds=last_progress_age_seconds,
            ),
        ):
            result = runner.invoke(app, ["server", "status"])

            assert result.exit_code == 0, result.output
            return " ".join(result.output.split())

    def test_service_status_current_job_flags_no_recent_progress(
        self,
        tmp_path: Path,
    ):
        fresh_status = self._service_status_current_job_output(
            tmp_path / "fresh",
            last_progress_age_seconds=2.0,
        )
        stalled_status = self._service_status_current_job_output(
            tmp_path / "stalled",
            last_progress_age_seconds=600.0,
        )

        assert "Current job:" in fresh_status
        assert "Current job:" in stalled_status
        assert "Progress: embedding source code sections 7 of 20" in stalled_status
        assert "no progress for" not in fresh_status
        assert "Warning: no progress for 10 minutes" in stalled_status
        assert stalled_status != fresh_status

    def test_service_status_distinguishes_waiting_from_processing(self):
        from ..cli._status_labels import (
            _status_busy_label,
            _status_jobs_label,
            _status_queue_label,
        )

        jobs: dict[str, object] = {
            "available": True,
            "running": 3,
            "working": 1,
            "waiting": 2,
        }

        assert _status_busy_label(jobs) == "processing 1 job; 2 waiting"
        assert _status_queue_label(jobs) == "2 waiting jobs; 1 active job"
        assert (
            _status_jobs_label({**jobs, "total": 5, "phases": {"done": 2}})
            == "2 finished, 1 active, 2 waiting, 0 failed"
        )

    def test_service_status_only_waiting_jobs_are_not_processing(self):
        from ..cli._status_labels import _status_busy_label, _status_queue_label

        jobs: dict[str, object] = {
            "available": True,
            "running": 2,
            "working": 0,
            "waiting": 2,
        }

        assert _status_busy_label(jobs) == "2 jobs waiting"
        assert _status_queue_label(jobs) == "2 waiting jobs; 0 active jobs"

    def test_service_status_does_not_derive_the_split_from_running(self):
        """Running jobs with no working or waiting count are not reported.

        Subtracting a waiting count from ``running`` here would render a split
        the service never stated. Mutation caught: computing ``working`` as
        ``running - waiting`` makes the busy label "processing 2 jobs" instead
        of the not-reported marker.
        """
        from ..cli._status_labels import (
            _status_busy_label,
            _status_jobs_label,
            _status_queue_label,
        )

        jobs: dict[str, object] = {"available": True, "running": 2}

        assert _status_busy_label(jobs) == NOT_REPORTED
        assert _status_queue_label(jobs) == NOT_REPORTED
        assert _status_jobs_label(jobs) == NOT_REPORTED

    def test_service_status_jobs_summary_carries_the_service_split(self):
        """The counts come from the summary, not from the bounded page.

        The probe asks for a handful of jobs, so a page can hold no waiter
        while the service reports several. Mutation caught: counting waiters
        among the returned records reports 0 waiting here.
        """
        from ..cli._status_render import _jobs_summary_from_result

        working_job: dict[str, object] = {
            "id": "a",
            "phase": "running",
            "waiting_on": None,
            "started_at": 1.0,
        }
        writer_waiter: dict[str, object] = {
            "id": "b",
            "phase": "running",
            "waiting_on": "writer",
            "started_at": 2.0,
        }
        admission_waiter: dict[str, object] = {
            "id": "c",
            "phase": "awaiting_admission",
            "waiting_on": "admission",
            "started_at": 3.0,
        }
        summary = _jobs_summary_from_result(
            {
                "jobs": [working_job],
                "total": 4,
                "returned": 1,
                "summary": {"running": 4, "working": 1, "waiting": 3},
            }
        )

        assert summary["working"] == 1
        assert summary["waiting"] == 3
        assert "queued" not in summary

        shown = _jobs_summary_from_result(
            {
                "jobs": [working_job, writer_waiter, admission_waiter],
                "summary": {"running": 3, "working": 1, "waiting": 2},
            }
        )

        current = cast("list[dict[str, object]]", shown["current_jobs"])
        assert [job["id"] for job in current] == ["a"]

    def test_service_status_port_only_json(self, tmp_path: Path):
        """server status --port can inspect a reachable service without service.json."""
        with (
            _isolated_status_dir(tmp_path),
            _serving(
                _status_contract_server(
                    tmp_path, health=_ready_health_payload(), jobs=_idle_jobs_payload()
                )
            ) as port,
        ):
            result = runner.invoke(
                app,
                ["server", "status", "--port", str(port), "--json"],
            )

            assert result.exit_code == 0
            envelope = cast("dict[str, object]", json.loads(result.stdout))
            data = cast("dict[str, object]", envelope["data"])
            assert data["service_json_present"] is False
            assert data["port"] == port
            assert data["state"] == "running"
            operational = cast("dict[str, object]", data["operational"])
            next_action = cast("str", operational["next_action"])
            assert f"--port {port}" in next_action
            assert "server info" not in next_action

    def test_service_status_sparse_health_uses_reported_absence_language(
        self, tmp_path: Path
    ):
        with (
            _isolated_status_dir(tmp_path),
            _serving(
                _status_contract_server(
                    tmp_path, health={"status": "ready"}, jobs=_idle_jobs_payload()
                )
            ) as port,
        ):
            result = runner.invoke(
                app,
                ["server", "status", "--port", str(port), "--verbose"],
            )

            assert result.exit_code == 0, result.output
            labels = _label_values(result.output)
            assert labels["Requests"] == "ready for requests"
            assert "Health" not in labels
            assert labels["Search models"] == "not reported by service"
            assert labels["Reranking"] == "not reported by service"
            assert labels["Loaded projects"] == "not reported by service"
            assert labels["Uptime"] == "not reported by service"
            assert "unknown" not in result.output.lower()

    def test_service_status_missing_health_status_is_reported_absence(
        self, tmp_path: Path
    ) -> None:
        with (
            _isolated_status_dir(tmp_path),
            _serving(
                _status_contract_server(
                    tmp_path, health={"uptime_s": 12}, jobs=_idle_jobs_payload()
                )
            ) as port,
        ):
            result = runner.invoke(
                app,
                ["server", "status", "--port", str(port)],
            )

            assert result.exit_code == 4, result.output
            labels = _label_values(result.output)
            assert labels["Server"] == ServiceLifecycle.CRASHED_PORT_SILENT.label
            assert labels["Requests"] == "not reported by service"
            assert "Health" not in labels
            assert labels["Uptime"] == "12 seconds"
            assert "unknown" not in result.output.lower()

    def test_service_status_jobs_error_is_reported_absence(
        self, tmp_path: Path
    ) -> None:
        with (
            _isolated_status_dir(tmp_path),
            _serving(
                _status_contract_server(
                    tmp_path,
                    health={"status": "ready", "uptime_s": 60},
                    jobs={
                        "ok": False,
                        "error": "jobs_unavailable",
                        "message": "Job summary is not available.",
                    },
                    jobs_status_code=503,
                )
            ) as port,
        ):
            result = runner.invoke(
                app,
                ["server", "status", "--port", str(port)],
            )

            assert result.exit_code == 0, result.output
            labels = _label_values(result.output)
            assert labels["Server"] == "running"
            assert labels["Requests"] == "ready for requests"
            assert "Health" not in labels
            assert labels["Busy"] == "not reported by service"
            assert labels["Queue"] == "not reported by service"
            assert labels["Processed jobs"] == "not reported by service"
            assert labels["Current job"] == "not reported by service"
            assert "unknown" not in result.output.lower()
            assert "unavailable" not in result.output.lower()

    def test_service_status_port_only_verbose_uses_network_language(
        self, tmp_path: Path
    ) -> None:
        """Port-only verbose output should not expose raw yes/no socket labels."""
        with _isolated_status_dir(tmp_path):
            port = _find_free_port()
            result = runner.invoke(
                app,
                ["server", "status", "--port", str(port), "--verbose"],
            )

            assert result.exit_code == 3
            assert "Local record: not found" in result.output
            assert "Process: not reported" in result.output
            assert f"Address: http://127.0.0.1:{port}" in result.output
            assert "Network: not accepting connections" in result.output
            labels = _label_values(result.output)
            assert labels["Server"] == "stopped"
            assert "State" not in labels
            assert "Process ID:" not in result.output
            assert "not checked" not in result.output
            assert "not recorded" not in result.output
            assert "PID:" not in result.output
            assert "Port:" not in result.output
            assert "Port listening" not in result.output
            assert "Port listening: yes" not in result.output
            assert "Port listening: no" not in result.output
            assert "Service file:" not in result.output
            assert "Service record:" not in result.output

    def test_service_status_port_ignores_stale_service_json(self, tmp_path: Path):
        """server status --port ignores stale service.json."""
        import json

        with (
            _isolated_status_dir(tmp_path),
            _serving(
                _status_contract_server(
                    tmp_path, health=_ready_health_payload(), jobs=_idle_jobs_payload()
                )
            ) as port,
        ):
            _write_service_status(pid=99999999, port=1)
            result = runner.invoke(
                app,
                ["server", "status", "--port", str(port), "--json"],
            )

            assert result.exit_code == 0
            envelope = cast("dict[str, object]", json.loads(result.stdout))
            data = cast("dict[str, object]", envelope["data"])
            assert data["service_json_present"] is True
            assert data["pid_alive"] is False
            assert data["port"] == port
            assert data["state"] == "running"
            operational = cast("dict[str, object]", data["operational"])
            assert operational["status_file_port"] == 1

            human = runner.invoke(
                app,
                ["server", "status", "--port", str(port)],
            )

            assert human.exit_code == 0, human.output
            lines = _plain_lines(human.output)
            assert (
                lines[0] == "Local record points to http://127.0.0.1:1; "
                f"checking http://127.0.0.1:{port}."
            )
            assert f"Address: http://127.0.0.1:{port}" in human.output
            assert "probing" not in human.output
            assert "Status file port" not in human.output


class TestUnreachableStaysASentinelNotAnEscape:
    """Repointing the health call must not turn unreachability into an exception.

    The health owner returns a sentinel rather than raising precisely because
    these two verbs are broker-facing: each must emit exactly one structured
    outcome on every exit path. If an exception escaped the probe, a supervising
    caller would see a crash instead of an envelope, so this asserts the
    property at the verb rather than at the function.
    """

    def _one_envelope(self, output: str) -> dict[str, object]:
        payloads = [
            cast("dict[str, object]", json.loads(line))
            for line in output.splitlines()
            if line.strip().startswith("{")
        ]
        assert len(payloads) == 1, f"expected exactly one envelope, got {payloads}"
        return payloads[0]

    def test_stop_against_a_dead_port_emits_one_success_envelope(
        self, tmp_path: Path
    ) -> None:
        with _isolated_status_dir(tmp_path):
            port = _find_free_port()
            result = runner.invoke(
                app, ["server", "stop", "--port", str(port), "--json"]
            )
            envelope = self._one_envelope(result.output)

        # Nothing was listening, so the probe returned its sentinel and the verb
        # treated it as an ordinary branch: an idempotent success, exit 0.
        assert result.exit_code == 0
        assert envelope["ok"] is True
        data = envelope["data"]
        assert isinstance(data, dict)
        typed_data = cast("dict[str, object]", data)
        assert typed_data["status"] == "already_stopped"

    def test_status_against_a_dead_port_emits_one_envelope(
        self, tmp_path: Path
    ) -> None:
        with _isolated_status_dir(tmp_path):
            port = _find_free_port()
            result = runner.invoke(
                app, ["server", "status", "--port", str(port), "--json"]
            )
            envelope = self._one_envelope(result.output)

        # Whatever the verdict, it is a rendered envelope rather than a
        # traceback: the unreachable probe did not escape as an exception.
        assert isinstance(envelope, dict)
        assert "Traceback" not in result.output
