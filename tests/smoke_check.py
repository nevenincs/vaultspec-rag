"""Smoke checks for built distribution artifacts.

Run against an installed wheel or sdist to verify that the package is
importable, exposes expected metadata and package data, enrolls both native
project MCP targets or holds them for the operator's approval where Core asks
for one, and that both console-script entry points
(``vaultspec-rag`` and ``vaultspec-search-mcp``) are functional.

Usage from CI::

    uv run --isolated --no-project --with dist/*.whl tests/smoke_check.py

This script is NOT a pytest test suite.  Functions are named ``check_*``
(not ``test_*``) and the file is named ``smoke_check.py`` (not
``*_test.py``) to prevent pytest from collecting it.  Failures call
``sys.exit(1)`` which would kill the pytest runner.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from importlib.resources import files
from pathlib import Path
from typing import Any

from packaging.requirements import Requirement
from packaging.version import Version


def _fail(msg: str) -> None:
    print(f"FAIL: {msg}", file=sys.stderr)
    sys.exit(1)


def _run_script(name: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a console script, falling back to ``python -m`` if not on PATH."""
    script = shutil.which(name)
    if script:
        cmd = [script, *args]
    else:
        module = name.replace("-", "_")
        if name == "vaultspec-search-mcp":
            module = "vaultspec_rag.mcp_server"
        elif name == "vaultspec-rag":
            module = "vaultspec_rag.cli"
        cmd = [sys.executable, "-m", module, *args]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def check_interpreter_under_test() -> None:
    """Verify this runs on the interpreter the smoke matrix asked for.

    The workflow installs a matrix interpreter and points ``UV_PYTHON`` at it.
    If that stopped taking effect, every leg would smoke-test the floor and a
    green matrix would prove one interpreter twice. This lives here rather
    than in a workflow step for the reason every other interpreter assertion
    does: this process IS the interpreter in question, so the check costs
    nothing, cannot be pasted into one job and forgotten in another, and runs
    identically against a wheel on a laptop.
    """
    want = os.environ.get("UV_PYTHON", "")
    got = f"{sys.version_info[0]}.{sys.version_info[1]}"
    if want and not want.startswith(got):
        _fail(f"UV_PYTHON asks for {want}, running {sys.version.split()[0]}")
    print(f"PASS: smoke-testing under Python {sys.version.split()[0]}")


def check_import() -> None:
    try:
        import vaultspec_rag  # noqa: F401
    except ImportError as exc:
        _fail(f"import vaultspec_rag raised {exc}")
    print("PASS: import vaultspec_rag")


def check_version_metadata() -> None:
    version = importlib.metadata.version("vaultspec-rag")
    if not version:
        _fail("importlib.metadata.version returned empty string")
    print(f"PASS: version = {version}")


def check_entry_points_registered() -> None:
    """Verify that [project.scripts] entry points are in wheel metadata."""
    eps = importlib.metadata.entry_points()
    console_scripts = {ep.name for ep in eps if ep.group == "console_scripts"}
    for name in ("vaultspec-rag", "vaultspec-search-mcp"):
        if name not in console_scripts:
            _fail(
                f"console_scripts entry point '{name}' not found in metadata.\n"
                f"  Available: {sorted(console_scripts)}"
            )
    print("PASS: both console_scripts entry points registered")


def check_canonical_mcp_builtin() -> None:
    """Verify that the wheel contains the canonical mode-aware MCP source."""
    source = files("vaultspec_rag.builtins") / "mcps" / "vaultspec-rag.builtin.json"
    actual = json.loads(source.read_text(encoding="utf-8"))
    expected = {
        "command": "@@VAULTSPEC_INSTALL_MODE_COMMAND@@",
        "args": ["@@VAULTSPEC_INSTALL_MODE_ARGS@@"],
        "_vaultspec_mode_package": "vaultspec-rag",
        "_vaultspec_mode_module": "vaultspec_rag.server",
        "_vaultspec_mode_tool_spec": "vaultspec-rag[mcp]",
    }
    if actual != expected:
        _fail(f"canonical MCP builtin mismatch: {actual!r}")
    print("PASS: canonical MCP builtin is installed")


def check_published_core_floor() -> None:
    """Verify the artifact requires the published native-MCP Core release."""
    requirements = importlib.metadata.requires("vaultspec-rag") or []
    core = next(
        Requirement(requirement)
        for requirement in requirements
        if Requirement(requirement).name == "vaultspec-core"
    )
    if str(core.specifier) != ">=0.3.10":
        _fail(f"vaultspec-core floor is {core.specifier}, expected >=0.3.10")
    installed = Version(importlib.metadata.version("vaultspec-core"))
    if not core.specifier.contains(installed, prereleases=True):
        _fail(f"resolved vaultspec-core {installed} does not satisfy {core.specifier}")
    try:
        from vaultspec_core.core.mcps import mcp_status, mcp_sync, mcp_uninstall
    except ImportError as exc:
        _fail(f"published vaultspec-core lacks required MCP lifecycle APIs: {exc}")
    if not all(callable(api) for api in (mcp_status, mcp_sync, mcp_uninstall)):
        _fail("published vaultspec-core MCP lifecycle exports are not callable")
    print(f"PASS: published vaultspec-core {installed} satisfies {core.specifier}")


def check_cli_help() -> None:
    result = _run_script("vaultspec-rag", ["--help"])
    if result.returncode != 0:
        _fail(
            f"vaultspec-rag --help exited {result.returncode}\n"
            f"  stderr: {result.stderr.strip()}"
        )
    print("PASS: vaultspec-rag --help -> exit 0")


def check_mcp_help() -> None:
    """Verify vaultspec-search-mcp starts and exits cleanly with --help."""
    result = _run_script("vaultspec-search-mcp", ["--help"])
    if result.returncode != 0:
        _fail(
            f"vaultspec-search-mcp --help exited {result.returncode}\n"
            f"  stderr: {result.stderr.strip()}"
        )
    print("PASS: vaultspec-search-mcp --help exits 0")


def _install_into(target: Path) -> dict[str, Any]:
    """Run the installed CLI's MCP install and return each provider's outcome."""
    result = _run_script(
        "vaultspec-rag",
        [
            "install",
            "--target",
            str(target),
            "--no-provision",
            "--no-torch-config",
            "--mcp",
            "--json",
        ],
    )
    if result.returncode != 0:
        _fail(
            f"installed vaultspec-rag install exited {result.returncode}\n"
            f"  stdout: {result.stdout.strip()}\n"
            f"  stderr: {result.stderr.strip()}"
        )
    return json.loads(result.stdout)["data"]


def _held_for_approval(target: Path, install: dict[str, Any]) -> bool:
    """Whether Core held the server back for its operator's approval.

    A Core that asks its operator to approve an executable definition at a
    terminal enrolls nothing until they have, and no script can answer for
    them. An install that was held must have enrolled nothing, on either
    provider, and must have said how to approve. The install replaces Core's
    per-provider trust warnings with one warning of its own, so the approval
    is named once, in the install's warnings.
    """
    providers = install["sync_providers"]
    held = [name for name, outcome in providers.items() if outcome["skipped"]]
    if not held:
        return False
    if set(held) != {"claude", "codex"} or (target / ".mcp.json").exists():
        _fail(f"the server was held for {held} and enrolled elsewhere")
    warnings = " ".join(install["warnings"])
    if "vaultspec-rag install" not in warnings or "approve" not in warnings:
        _fail(
            "the install held the server back without naming the approval: "
            f"{warnings!r}"
        )
    return True


def check_installed_package_enrollment() -> None:
    """Run the installed CLI and verify both provider-native project targets."""
    from vaultspec_core.core.mcps import mcp_status, mcp_uninstall

    with tempfile.TemporaryDirectory(prefix="vaultspec-rag-smoke-") as raw_target:
        target = Path(raw_target)
        if _held_for_approval(target, _install_into(target)):
            print("PASS: installed CLI holds its MCP server for operator approval")
            return

        claude = json.loads((target / ".mcp.json").read_text(encoding="utf-8"))
        codex = tomllib.loads(
            (target / ".codex" / "config.toml").read_text(encoding="utf-8")
        )
        expected_args = [
            "--from",
            "vaultspec-rag[mcp]",
            "python",
            "-m",
            "vaultspec_rag.server",
        ]
        expected = {"command": "uvx", "args": expected_args}
        if claude.get("mcpServers", {}).get("vaultspec-rag") != expected:
            _fail("installed CLI did not enroll canonical Claude project entry")
        if codex.get("mcp_servers", {}).get("vaultspec-rag") != expected:
            _fail("installed CLI did not enroll canonical Codex project entry")
        status = mcp_status(provider="all", scope="project", target_dir=target)
        providers = status.get("providers")
        if not isinstance(providers, dict) or set(providers) != {"claude", "codex"}:
            _fail(f"published Core status omitted native providers: {providers!r}")
        preview = mcp_uninstall(
            target,
            dry_run=True,
            provider="all",
            scope="project",
            names=frozenset({"vaultspec-rag"}),
        )
        if preview.pruned != 2 or set(preview.per_tool) != {"claude", "codex"}:
            _fail("published Core selective uninstall preview did not prune both hosts")
    print("PASS: installed CLI enrolls both native MCP project targets")


if __name__ == "__main__":
    check_interpreter_under_test()
    check_import()
    check_version_metadata()
    check_entry_points_registered()
    check_canonical_mcp_builtin()
    check_published_core_floor()
    check_cli_help()
    check_mcp_help()
    check_installed_package_enrollment()
    print("\nAll smoke checks passed.")
