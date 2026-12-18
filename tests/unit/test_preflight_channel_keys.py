"""Preflight warning for channels.json keys the core does not read."""

from __future__ import annotations

import json
from pathlib import Path

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.preflight.check import PreflightContext
from slack_cli_agent.preflight.checks import ChannelUnknownKeysCheck, ProfileUnknownKeysCheck
from slack_cli_agent.preflight.suite import PreflightSuite


def make_profile(tmp_path: Path) -> Profile:
    return Profile.from_dict(
        {
            "name": "example",
            "primary_engine": {"type": "claude", "binary": str(tmp_path / "bin"), "model": "m"},
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
        }
    )


def write_channels(profile: Profile, data: dict) -> None:
    path = profile.paths.channels
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_channels_file_with_invalid_utf8_is_not_judged(tmp_path: Path) -> None:
    profile = make_profile(tmp_path)
    profile.paths.channels.parent.mkdir(parents=True, exist_ok=True)
    profile.paths.channels.write_bytes(b"\xff")
    result = ChannelUnknownKeysCheck().run(PreflightContext(profile=profile))
    assert result.ok is True


def test_profile_unknown_keys_check_is_in_the_standard_check_list() -> None:
    names = [check.name for check in PreflightSuite().checks]
    assert ProfileUnknownKeysCheck.name in names

class TestChannelUnknownKeysCheck:
    def test_passes_without_config(self, tmp_path: Path) -> None:
        result = ChannelUnknownKeysCheck().run(PreflightContext(profile=make_profile(tmp_path)))
        assert result.ok is True

    def test_known_and_core_read_extra_keys_pass(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_channels(
            profile,
            {"C1": {"name": "x", "effort": "low", "advisor": False, "shadow_judge": True}},
        )
        result = ChannelUnknownKeysCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_unknown_key_warns_with_channel_and_key(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        write_channels(profile, {"C1": {"name": "x", "tool_enforcment": "strict"}})
        result = ChannelUnknownKeysCheck().run(PreflightContext(profile=profile))
        assert result.ok is False
        assert result.fatal is False
        assert "C1" in result.detail
        assert "tool_enforcment" in result.detail

    def test_unreadable_file_is_not_judged(self, tmp_path: Path) -> None:
        profile = make_profile(tmp_path)
        profile.paths.channels.parent.mkdir(parents=True, exist_ok=True)
        profile.paths.channels.write_text("{", encoding="utf-8")
        result = ChannelUnknownKeysCheck().run(PreflightContext(profile=profile))
        assert result.ok is True

    def test_is_in_the_standard_check_list(self) -> None:
        names = [check.name for check in PreflightSuite().checks]
        assert ChannelUnknownKeysCheck.name in names
