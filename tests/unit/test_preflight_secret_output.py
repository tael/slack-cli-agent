"""Boot checks must not write credential file content to stdout or the log."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.preflight.check import CheckResult, PreflightCheck, PreflightContext
from slack_cli_agent.preflight.checks import McpCredentialCheck
from slack_cli_agent.preflight.runner import PreflightRunner
from slack_cli_agent.preflight.suite import PreflightSuite


def _profile(tmp_path: Path, mcp_servers: dict[str, object] | None = None) -> Profile:
    return Profile.from_dict(
        {
            "name": "example",
            "primary_engine": {"type": "claude", "binary": str(tmp_path / "claude_bin"), "model": "m"},
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
            "mcp_servers": mcp_servers or {},
        },
    )


def _output(check: PreflightCheck, profile: Profile) -> str:
    report = PreflightRunner([check]).run_all(PreflightContext(profile=profile))
    assert report.bootable is False
    out = io.StringIO()
    PreflightSuite().report_to(report, out)
    return out.getvalue()


def test_undecodable_credential_file_blocks_boot_without_leaking(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret = tmp_path / "token"
    secret.write_text("DUMMY-SECRET-123", encoding="utf-16")
    profile = _profile(tmp_path, {"server": {"command": "x", "env": {"T": f"${{file:{secret}}}"}}})

    out = _output(McpCredentialCheck(), profile)

    assert "UTF-8" in out
    for text in (out, caplog.text):
        assert "D\\x00U" not in text
        assert "\\xff\\xfe" not in text


class _LeakingCheck(PreflightCheck):
    name = "leaking"

    def run(self, ctx: PreflightContext) -> CheckResult:
        cause = KeyError("-".join(("DUMMY", "CAUSE")))
        raise ValueError("-".join(("DUMMY", "SECRET"))) from cause


def test_exception_arguments_reach_neither_stdout_nor_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    out = _output(_LeakingCheck(), _profile(tmp_path))

    assert "ValueError" in out
    assert "in run" in caplog.text
    for text in (out, caplog.text):
        assert "DUMMY-SECRET" not in text
        assert "DUMMY-CAUSE" not in text
