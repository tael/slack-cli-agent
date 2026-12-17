from __future__ import annotations

from pathlib import Path

import pytest

from slack_cli_agent.engine import environment
from slack_cli_agent.engine.environment import (
    CURL_HOME_DIR,
    ClaudeEnvironmentPolicy,
    CodexEnvironmentPolicy,
    GeminiEnvironmentPolicy,
)


def test_every_engine_gets_the_bundled_curl_home() -> None:
    for policy in (
        ClaudeEnvironmentPolicy(profile_name="bot"),
        GeminiEnvironmentPolicy(profile_name="bot"),
        CodexEnvironmentPolicy(profile_name="bot"),
    ):
        env = policy.build({"PATH": "/bin"})
        assert env["CURL_HOME"] == str(CURL_HOME_DIR)
        assert Path(env["CURL_HOME"]).is_absolute()


def test_config_caps_connect_and_stall_at_ten_seconds() -> None:
    lines = (CURL_HOME_DIR / ".curlrc").read_text().splitlines()
    assert lines == ["connect-timeout = 10", "speed-limit = 1", "speed-time = 10"]


def test_missing_dir_is_not_exported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(environment, "CURL_HOME_DIR", tmp_path / "none")
    env = ClaudeEnvironmentPolicy(profile_name="bot").build({"PATH": "/bin"})
    assert "CURL_HOME" not in env

