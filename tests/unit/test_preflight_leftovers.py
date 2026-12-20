"""Preflight warnings: profile permissions, AppleDouble leftovers, and their persistence."""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path

import pytest

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.preflight.check import CheckResult, PreflightContext
from slack_cli_agent.preflight.checks import ProfilePermissionCheck
from slack_cli_agent.preflight.leftover_checks import AppleDoubleLeftoverCheck
from slack_cli_agent.preflight.runner import PreflightReport
from slack_cli_agent.preflight.suite import PreflightSuite


def make_profile(tmp_path: Path) -> Profile:
    return Profile.from_dict(
        {
            "name": "example",
            "primary_engine": {"type": "claude", "binary": str(tmp_path / "claude_bin"), "model": "m"},
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
        }
    )


def test_clean_directories_pass(tmp_path: Path) -> None:
    result = AppleDoubleLeftoverCheck().run(PreflightContext(profile=make_profile(tmp_path)))
    assert result.ok is True


def test_leftover_in_state_dir_warns_without_deleting(tmp_path: Path) -> None:
    profile = make_profile(tmp_path)
    profile.state_dir.mkdir(parents=True, exist_ok=True)
    stray = profile.state_dir / "._profile.json"
    stray.write_bytes(b"x")
    result = AppleDoubleLeftoverCheck().run(PreflightContext(profile=profile))
    assert result.ok is False
    assert result.fatal is False
    assert "._profile.json" in result.detail
    assert stray.exists()


def test_many_leftovers_are_counted_not_all_named(tmp_path: Path) -> None:
    profile = make_profile(tmp_path)
    profile.state_dir.mkdir(parents=True, exist_ok=True)
    for index in range(8):
        (profile.state_dir / f"._f{index}").write_bytes(b"x")
    result = AppleDoubleLeftoverCheck().run(PreflightContext(profile=profile))
    assert "8건" in result.detail
    assert "외 3건" in result.detail


def test_warning_reaches_the_log(caplog: pytest.LogCaptureFixture) -> None:
    suite = PreflightSuite(checks=[AppleDoubleLeftoverCheck()])
    report = PreflightReport(
        results=(CheckResult(ok=False, detail="644 상태", fatal=False),),
        names=("profile_permissions",),
    )
    with caplog.at_level(logging.WARNING):
        suite.report_to(report, io.StringIO())
    assert any(
        record.levelno == logging.WARNING and "profile_permissions" in record.getMessage()
        for record in caplog.records
    )


def test_passing_check_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    suite = PreflightSuite(checks=[AppleDoubleLeftoverCheck()])
    report = PreflightReport(
        results=(CheckResult(ok=True, detail="통과"),), names=("appledouble_leftovers",)
    )
    with caplog.at_level(logging.INFO):
        suite.report_to(report, io.StringIO())
    assert caplog.records == []


class TestProfilePermissionCheck:
    """A profile can hold private values such as MCP server env, which loading cannot all screen out."""

    def _profile_file(self, tmp_path: Path, mode: int, *, mcp_env: bool = True) -> Profile:
        path = tmp_path / "example.json"
        data = {
            "name": "example",
            "primary_engine": {"type": "claude", "binary": str(tmp_path / "claude_bin"), "model": "m"},
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
        }
        if mcp_env:
            data["mcp_servers"] = {"어딘가": {"command": "node", "env": {"API_BASE": "https://x"}}}
        path.write_text(json.dumps(data), encoding="utf-8")
        path.chmod(mode)
        return Profile.load("example", [tmp_path])

    def test_passes_if_owner_only(self, tmp_path: Path) -> None:
        profile = self._profile_file(tmp_path, 0o600)
        result = ProfilePermissionCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_warns_if_others_can_read_it(self, tmp_path: Path) -> None:
        profile = self._profile_file(tmp_path, 0o644)
        result = ProfilePermissionCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is False
        assert "644" in result.detail

    def test_without_a_value_to_mask_permission_is_not_looked_at(self, tmp_path: Path) -> None:
        """Profiles live in the repo, so warning on ones with nothing to hide would warn forever."""
        profile = self._profile_file(tmp_path, 0o644, mcp_env=False)
        result = ProfilePermissionCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_does_not_judge_when_path_unknown(self, tmp_path: Path) -> None:
        """A profile built by from_dict has no source file; counting that as a violation invents a defect."""
        result = ProfilePermissionCheck().run(PreflightContext(profile=make_profile(tmp_path)))
        assert result.ok is True
