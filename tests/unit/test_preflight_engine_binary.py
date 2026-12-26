"""Preflight check on whether the engine binaries can be run."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.preflight.check import PreflightContext
from slack_cli_agent.preflight.checks import EngineBinaryCheck


def make_profile(tmp_path: Path, **overrides) -> Profile:
    data = {
        "name": "example",
        "primary_engine": {"type": "claude", "binary": str(tmp_path / "claude_bin"), "model": "m"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "state_dir": str(tmp_path / "state"),
    }
    data.update(overrides)
    return Profile.from_dict(data)


def make_executable(path: Path) -> None:
    path.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class TestEngineBinaryCheck:
    def test_a_missing_absolute_path_executable_file_fails(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        check = EngineBinaryCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "1차" in result.detail

    def test_an_existing_absolute_path_executable_file_passes(self, tmp_path: Path) -> None:
        binary = tmp_path / "claude_bin"
        make_executable(binary)
        profile = make_profile(
            tmp_path,
            primary_engine={"type": "claude", "binary": str(binary), "model": "m"},
        )
        check = EngineBinaryCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_name_found_via_path_checked_with_which(self, tmp_path: Path) -> None:
        profile = make_profile(
            tmp_path,
            primary_engine={"type": "codex", "binary": "python3", "model": "m"},
        )
        check = EngineBinaryCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_secondary_engine_is_also_confirmed(self, tmp_path: Path) -> None:
        binary = tmp_path / "claude_bin"
        make_executable(binary)
        profile = make_profile(
            tmp_path,
            primary_engine={"type": "claude", "binary": str(binary), "model": "m"},
            fallback_engine={
                "type": "codex",
                "binary": str(tmp_path / "no_such_binary"),
                "model": "m2",
            },
        )
        check = EngineBinaryCheck()
        result = check.run(PreflightContext(profile=profile))
        assert result.ok is False
        assert "2차" in result.detail

    @pytest.mark.parametrize("key", ["primary_engine", "fallback_engine"])
    @pytest.mark.parametrize(
        ("kind", "reason"),
        [("plain_file", "실행 권한이 없다"), ("directory", "디렉터리다")],
    )
    def test_an_absolute_path_that_cannot_run_fails(self, tmp_path: Path, key: str, kind: str, reason: str) -> None:
        make_executable(tmp_path / "claude_bin")
        target = tmp_path / kind
        if kind == "directory":
            target.mkdir()
        else:
            target.write_text("#!/bin/sh\n", encoding="utf-8")
            target.chmod(0o644)
        engine_type = "claude" if key == "primary_engine" else "codex"
        profile = make_profile(tmp_path, **{key: {"type": engine_type, "binary": str(target), "model": "m"}})
        result = EngineBinaryCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert str(target) in result.detail
        assert reason in result.detail

    def test_a_symlink_to_an_executable_passes(self, tmp_path: Path) -> None:
        make_executable(tmp_path / "real_bin")
        link = tmp_path / "claude_bin"
        link.symlink_to(tmp_path / "real_bin")
        result = EngineBinaryCheck().run(PreflightContext(profile=make_profile(tmp_path)))
        assert result.ok is True, result.detail
