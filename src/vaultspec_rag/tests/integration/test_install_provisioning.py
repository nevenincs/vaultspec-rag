"""Real installation integration behavior: provisioning."""

from __future__ import annotations

import io
import json
from pathlib import Path  # noqa: TC003
from typing import TYPE_CHECKING

import pytest

from ...commands._install import install_run
from ...config._types import EnvVar
from .._provision_fixtures import result_for
from ..conftest import managed_env
from ._install_helpers import (
    _CONSUMER_PYPROJECT,
)

if TYPE_CHECKING:
    from ...commands._models import InstallReport

pytestmark = [pytest.mark.integration]


class TestProvisioningReport:
    @pytest.fixture(scope="class")
    @classmethod
    def provisioned_report(
        cls, tmp_path_factory: pytest.TempPathFactory
    ) -> InstallReport:
        """Install once into a workspace of its own; every test reads the report.

        A provisioning install takes about a minute and the tests below only
        read what it reported, so it runs once. The home and the managed
        service directory are redirected for the length of the install, so
        what it records lands in neither the operator's nor another test's.
        """
        root = tmp_path_factory.mktemp("provisioned")
        workspace = root / "workspace"
        home = root / "mcp-home"
        status_dir = root / "managed"
        for directory in (workspace, home, status_dir):
            directory.mkdir()
        (workspace / "pyproject.toml").write_text(
            _CONSUMER_PYPROJECT, encoding="utf-8", newline=""
        )
        with managed_env(
            USERPROFILE=str(home),
            HOME=str(home),
            **{EnvVar.STATUS_DIR.value: str(status_dir)},
        ):
            return install_run(
                path=workspace,
                provision=True,
                local_only=True,
                provision_skip={"models"},
                assume_yes=True,
            )

    def test_report_carries_a_provisioning_outcome(
        self, provisioned_report: InstallReport
    ) -> None:
        assert provisioned_report.provision_outcome is not None
        steps = {r.step for r in provisioned_report.provision_outcome.steps}
        # The enrollment torch step runs separately; the front door is told
        # to skip torch so it does not double-report. So the front-door
        # outcome carries the two fetch-and-go dependencies.
        assert "models" in {str(s) for s in steps}
        assert "qdrant" in {str(s) for s in steps}

    def test_json_provisioning_key_is_heterogeneous_and_serialisable(
        self, provisioned_report: InstallReport
    ) -> None:
        data = provisioned_report.to_dict()
        json.dumps(data)  # must not raise
        provisioning = data["provisioning"]
        assert provisioning is not None
        actions = {step["action"] for step in provisioning["steps"]}
        # models and qdrant are both opted out here, so both are skipped,
        # each carrying its own distinct reason (heterogeneous detail).
        details = {step["step"]: step["detail"] for step in provisioning["steps"]}
        assert "local-only" in details["qdrant"]
        assert details["models"] != details["qdrant"]
        assert "skipped" in actions

    def test_torch_enrollment_step_reports_configured_sync_pending(
        self, provisioned_report: InstallReport
    ) -> None:
        from ...torch_config._constants import TorchConfigAction

        # The enrollment torch step actually patched the consumer
        # pyproject; its honest two-phase state is the headline the
        # renderer must surface as "configured, sync pending".
        assert provisioned_report.torch_config_action == TorchConfigAction.APPLIED
        assert provisioned_report.torch_sync_action == "skipped"

    def test_rendered_report_surfaces_heterogeneous_provisioning_wording(
        self, provisioned_report: InstallReport
    ) -> None:
        from rich.console import Console

        from ...cli import _render
        from ...cli._render import _render_install_report

        buffer = io.StringIO()
        captured = Console(
            file=buffer, force_terminal=False, legacy_windows=False, width=200
        )
        original = _render._cli.console
        _render._cli.console = captured  # not a mock: swap restored in finally
        try:
            _render_install_report(provisioned_report)
        finally:
            _render._cli.console = original

        output = buffer.getvalue()
        # The qdrant binary skip and the models skip both render honestly...
        assert "Qdrant binary: skipped" in output
        assert "local-only" in output
        # ...and the provisioning summary line is present and bounded.
        assert "Provisioning:" in output

    def test_dry_run_provisioning_previews_without_writing(
        self, fresh_workspace: Path, isolated_status_dir: Path
    ) -> None:
        from ...commands._provision import ProvisionAction, ProvisionStep

        (fresh_workspace / "pyproject.toml").write_text(
            _CONSUMER_PYPROJECT, encoding="utf-8", newline=""
        )
        report = install_run(
            path=fresh_workspace,
            provision=True,
            dry_run=True,
            provision_skip={"models"},
            assume_yes=True,
        )
        assert report.provision_outcome is not None
        assert report.provision_outcome.dry_run is True
        # A dry-run preview must not have provisioned a qdrant binary into
        # the isolated managed dir nor disturbed the live service.
        qdrant = result_for(report.provision_outcome, ProvisionStep.QDRANT)
        assert qdrant is not None
        assert qdrant.action in {ProvisionAction.DRY_RUN, ProvisionAction.SKIPPED}
        assert not (isolated_status_dir / "bin").exists()
