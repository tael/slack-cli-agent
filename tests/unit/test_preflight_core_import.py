"""Block core module import failures at the startup gate.

worker and ingress import `core.application` late, only after preflight passes. If preflight does not try that import,
a broken core passes as startable and the ImportError exits with code 1, so launchd restarts every 10 seconds. It must
exit with the config-error code (78) so run.sh leaves a block marker and restarts stop.
"""

from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path

import pytest

from slack_cli_agent.cli import BLOCKED_EXIT, WorkerCommand
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.preflight.check import PreflightContext
from slack_cli_agent.preflight.suite import PreflightSuite

CORE_MODULE = "slack_cli_agent.core.application"


def make_profile(tmp_path: Path) -> Profile:
    return Profile.from_dict(
        {
            "name": "example",
            "primary_engine": {
                "type": "claude",
                "binary": str(tmp_path / "claude_bin"),
                "model": "m",
            },
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
        }
    )


def _import_check(suite: PreflightSuite):
    from slack_cli_agent.preflight.code_checks import CoreImportCheck

    found = [c for c in suite.checks if isinstance(c, CoreImportCheck)]
    assert found, "표준 점검 목록에 코어 import 점검이 없다"
    return found[0]


def test_standard_check_catches_core_import_failure_as_unable_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A None in sys.modules makes importing that name raise ImportError.
    monkeypatch.setitem(sys.modules, CORE_MODULE, None)
    report = PreflightSuite().run(make_profile(tmp_path))

    hits = [r for r in report.fatal_failures() if CORE_MODULE in r.detail]
    assert hits, [r.detail for r in report.results]
    assert report.bootable is False


def test_normal_core_passes(tmp_path: Path) -> None:
    check = _import_check(PreflightSuite())
    result = check.run(PreflightContext(profile=make_profile(tmp_path)))
    assert result.ok is True, result.detail


def test_exception_during_import_is_also_recorded_as_failure(tmp_path: Path) -> None:
    from slack_cli_agent.preflight.code_checks import CoreImportCheck

    pkg = tmp_path / "broken_core_pkg_w5"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    sys.path.insert(0, str(tmp_path))
    try:
        result = CoreImportCheck(modules=("broken_core_pkg_w5",)).run(PreflightContext(profile=make_profile(tmp_path)))
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop("broken_core_pkg_w5", None)
    assert result.ok is False
    assert result.fatal is True
    assert "broken_core_pkg_w5" in result.detail
    assert "boom" in result.detail


def test_worker_gate_ends_with_78_on_core_import_failure(tmp_path: Path) -> None:
    from slack_cli_agent.preflight.code_checks import CoreImportCheck

    def raising_app(*_args, **_kwargs):
        raise AssertionError("게이트가 막았어야 앱 조립까지 오지 않는다")

    command = WorkerCommand(
        application_factory=raising_app,
        signal_register=lambda *_a: None,
        preflight_suite_factory=lambda: PreflightSuite(checks=(CoreImportCheck(modules=("no_such_core_module_w5",)),)),
    )
    args = argparse.Namespace(worker_id="worker", once=True, catch_up=False)
    out = io.StringIO()
    code = command.execute_with_profile(make_profile(tmp_path), args, out)
    assert code == BLOCKED_EXIT
    assert "no_such_core_module_w5" in out.getvalue()


@pytest.mark.parametrize("missing", ["slack_sdk", "slack_sdk.socket_mode"])
def test_standard_check_catches_missing_slack_sdk_as_unable_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    # core.application imports slack_sdk late, inside from_profile, and ingress imports socket_mode late, inside
    # _socket_mode_connect. Importing the core module alone does not reveal a missing SDK.
    import slack_cli_agent.core.application  # noqa: F401 - reproduces the already-imported state

    monkeypatch.setitem(sys.modules, missing, None)
    report = PreflightSuite().run(make_profile(tmp_path))

    # tmp_path may contain module names, so judge only by the core import check result.
    hits = [
        r
        for r in report.fatal_failures()
        if r.detail.startswith("코어 모듈 import 실패") and f"{missing} :" in r.detail
    ]
    assert hits, [r.detail for r in report.results]
    assert report.bootable is False


def test_a_missing_claude_sdk_is_a_fatal_finding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Checkout updates do not touch a bot's own venv, so a new dependency can be absent there."""
    from slack_cli_agent.preflight.code_checks import CoreImportCheck

    monkeypatch.setitem(sys.modules, "claude_agent_sdk", None)

    result = CoreImportCheck().run(PreflightContext(profile=make_profile(tmp_path)))

    assert not result.ok and "claude_agent_sdk" in result.detail
