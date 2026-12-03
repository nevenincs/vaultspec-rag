"""Focused real-behavior coverage for the managed service jobs surface."""

from __future__ import annotations

import json
import time
import urllib.parse
from typing import TYPE_CHECKING, cast

import pytest

if TYPE_CHECKING:
    from pathlib import Path

import vaultspec_rag.tests._admin_client as admin

from ...cli import app
from ._service_jobs_support import (
    _DEAD_PORT,
    _cli_jobs_payload,
    _jobs_http_server,
    _JobsHTTPHandler,
    _label_values,
    _plain_lines,
    runner,
)


@pytest.mark.unit
def test_job_detail_uses_plain_runtime_and_resource_language(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ...cli._service_jobs_presentation import render_job_detail

    render_job_detail(
        {
            "id": "runjob12",
            "source": "code",
            "trigger": "watcher",
            "phase": "running",
            "runtime_seconds": 12.0,
            "last_progress_age_seconds": 2.0,
            "progress": {"step": "embed", "completed": 2, "total": 5},
            "initiator": {
                "kind": "watcher",
                "command": "watcher_code_index",
                "project_root": str(tmp_path / "proj-a"),
            },
            "runtime": {
                "pid": 123,
                "user": "operator",
                "executable": str(tmp_path / ".venv" / "Scripts" / "python.exe"),
                "virtual_env": str(tmp_path / ".venv"),
            },
            "resources": {
                "current": {
                    "rss_mib": 10.0,
                    "cuda_allocated_mib": 20.0,
                    "cuda_reserved_mib": 30.0,
                }
            },
        }
    )

    output = capsys.readouterr().out
    values = _label_values(output)
    assert values["Status"] == "active"
    assert values["Started by"] == "automatic updates"
    assert values["Request"] == "automatic code index update"
    assert values["Job process id"] == "123"
    assert values["User"] == "operator"
    assert values["Python"] == ".venv/Scripts/python.exe"
    assert values["Python environment"] == ".venv"
    assert values["Memory"] == (
        "process RSS 10.0 MiB, GPU allocated 20.0 MiB, GPU reserved 30.0 MiB"
    )
    assert str(tmp_path / ".venv" / "Scripts" / "python.exe") not in output
    for forbidden in (
        "Initiator:",
        "Command:",
        "Process:",
        "watcher_code_index",
        "PID:",
        "OS user:",
        "Executable:",
        "Virtual env:",
    ):
        assert forbidden not in output
    assert "rss " not in output
    assert "cuda alloc" not in output
    assert "cuda reserved" not in output
    assert "Memory: memory " not in output
    assert "State:" not in output


@pytest.mark.unit
def test_jobs_job_id_detail_uses_precise_process_label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Keep the complete fixture path on one terminal line for label parsing.
    monkeypatch.setenv("COLUMNS", str(len(str(tmp_path / "proj-a")) + 40))
    now = time.time()
    payload = _cli_jobs_payload(tmp_path, now)
    jobs = cast("list[dict[str, object]]", payload["jobs"])
    payload["jobs"] = [jobs[0]]
    payload["total"] = 1
    payload["returned"] = 1
    payload["filters"] = {"limit": 20, "job_id": "runjob12"}

    with _jobs_http_server([payload]) as (_server, port):
        result = runner.invoke(
            app,
            ["server", "jobs", "--job-id", "runjob12", "--port", str(port)],
        )

    assert result.exit_code == 0, result.output
    request = urllib.parse.urlparse(_JobsHTTPHandler.paths[0])
    query = urllib.parse.parse_qs(request.query)
    assert query["job_id"] == ["runjob12"]
    values = _label_values(result.output)
    assert values["Address"] == f"http://127.0.0.1:{port}"
    assert values["Status"] == "active"
    assert values["Project"] == "proj-a"
    # The one value long enough to wrap, and a console that does not take the
    # width above breaks the line after its label, so it is read across lines.
    unwrapped = "".join("".join(_plain_lines(result.output)).split())
    assert "Path:" + "".join(str(tmp_path / "proj-a").split()) in unwrapped
    assert values["Job process id"] == "123"
    assert values["User"] == "operator"
    assert values["Started by"] == "automatic updates"
    assert values["Request"] == "automatic code index update"
    assert "Project root:" not in result.output
    assert "State:" not in result.output
    assert "Process: 123" not in result.output
    assert "PID:" not in result.output


@pytest.mark.unit
def test_jobs_job_id_detail_humanizes_cleanup_progress(
    tmp_path: Path,
) -> None:
    now = time.time()
    payload: dict[str, object] = {
        "jobs": [
            {
                "id": "cleanupjob",
                "source": "code",
                "trigger": "watcher",
                "phase": "error",
                "started_at": now - 12,
                "finished_at": now - 3,
                "result": "timed out",
                "progress": {"step": "delete removed", "completed": 0, "total": 1},
                "runtime_seconds": 9.0,
                "initiator": {
                    "kind": "watcher",
                    "command": "watcher_code_index",
                    "project_root": str(tmp_path / "proj-a"),
                },
            }
        ],
        "total": 1,
        "returned": 1,
        "summary": {"running": 0, "phases": {"error": 1}},
        "filters": {"limit": 20, "job_id": "cleanupjob"},
    }

    with _jobs_http_server([payload]) as (_server, port):
        result = runner.invoke(
            app,
            ["server", "jobs", "--job-id", "cleanupjob", "--port", str(port)],
        )

    assert result.exit_code == 0, result.output
    values = _label_values(result.output)
    assert values["Status"] == "failed"
    assert values["Progress"] == "removing stale source files 0 of 1"
    assert (
        values["Error"]
        == "the vector store did not respond in time; check qdrant health and retry"
    )
    assert "State:" not in result.output
    assert "delete removed" not in result.output


@pytest.mark.unit
def test_job_detail_only_reports_progress_freshness_while_running(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ...cli._service_jobs_presentation import render_job_detail

    base_job = {
        "id": "job1",
        "source": "code",
        "trigger": "watcher",
        "runtime_seconds": 2.0,
        "last_progress_age_seconds": 600.0,
        "progress": {
            "step": "embed + upsert chunks",
            "completed": 0,
            "total": 180,
        },
        "initiator": {
            "kind": "watcher",
            "command": "watcher_code_index",
            "project_root": str(tmp_path / "proj-a"),
        },
    }

    render_job_detail({**base_job, "phase": "running"})
    running_output = capsys.readouterr().out

    render_job_detail(
        {
            **base_job,
            "id": "failed1",
            "phase": "error",
            "result": "[Errno 28] No space left on device",
        }
    )
    failed_output = capsys.readouterr().out

    assert "10 minutes" in running_output
    assert "10 minutes" not in failed_output


@pytest.mark.unit
def test_jobs_json_preserves_raw_service_payload(
    tmp_path: Path,
) -> None:
    now = time.time()
    payload = _cli_jobs_payload(tmp_path, now)
    with _jobs_http_server([payload]) as (_server, port):
        result = runner.invoke(
            app,
            ["server", "jobs", "--limit", "5", "--port", str(port), "--json"],
        )

    assert result.exit_code == 0, result.output
    envelope = json.loads(result.output)
    assert envelope["ok"] is True
    jobs = envelope["data"]["jobs"]
    assert jobs[0]["trigger"] == "watcher"
    assert jobs[2]["result"] == "+3 /1 -0 (22231ms)"


@pytest.mark.unit
def test_jobs_watch_is_human_only() -> None:
    result = runner.invoke(
        app,
        ["server", "jobs", "--port", _DEAD_PORT, "--watch", "--json"],
    )
    assert result.exit_code == 2
    envelope = json.loads(result.output)
    assert envelope["error"] == "invalid_watch"


@pytest.mark.unit
def test_jobs_cli_mcp_parity() -> None:
    assert callable(admin.get_jobs)
    help_result = runner.invoke(app, ["server", "--help"])
    assert help_result.exit_code == 0
    assert "jobs" in help_result.stdout
