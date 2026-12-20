"""Minimal Slack credentials for MCP servers inside a run-as engine: no network, no real root."""

from __future__ import annotations

import json
import os
import pwd
import stat
import types
from pathlib import Path
from typing import Any

import pytest
from test_engine import profile_with, request

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine import mcp_credentials
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.claude_mcp_env import secret_var
from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.mcp.slack_readonly import CREDENTIALS_FILE_ENV
from slack_cli_agent.preflight.check import PreflightContext
from slack_cli_agent.preflight.isolation_checks import McpEngineCredentialsCheck

BOT = "xoxb-dummy-bot"
APP = "xapp-dummy-app"
USER = "xoxc-dummy-user"
COOKIE = "xoxd-dummy-cookie"
ENGINE_USER = "dummy-engine"
SERVER = "slack_readonly"


def write_source(tmp_path: Path, data: dict[str, str] | None = None, mode: int = 0o600) -> Path:
    path = tmp_path / "credentials.json"
    payload = {"bot_token": BOT, "app_token": APP, "user_token": USER, "user_cookie": COOKIE}
    path.write_text(json.dumps(payload if data is None else data), encoding="utf-8")
    path.chmod(mode)
    return path


@pytest.fixture
def chowns(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: calls.append((uid, gid)))
    monkeypatch.setattr(
        pwd, "getpwnam", lambda user: types.SimpleNamespace(pw_uid=4242, pw_gid=4343, pw_name=user),
    )
    return calls


def servers_profile(tmp_path: Path, source: Path, **extra: Any):
    return profile_with(
        {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
        tmp_path=tmp_path,
        mcp_servers={SERVER: {
            "command": "python", "args": ["-m", "slack_cli_agent.mcp.slack_readonly"],
            "env": {CREDENTIALS_FILE_ENV: str(source), **extra},
        }},
    )


def test_minimal_content_drops_the_app_token(tmp_path: Path) -> None:
    assert mcp_credentials.minimal_credentials(write_source(tmp_path)) == {
        "bot_token": BOT, "user_token": USER, "user_cookie": COOKIE,
    }


def test_minimal_content_omits_absent_keys(tmp_path: Path) -> None:
    source = write_source(tmp_path, {"bot_token": BOT, "app_token": APP})
    assert mcp_credentials.minimal_credentials(source) == {"bot_token": BOT}


def test_minimal_content_ignores_the_bot_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-from-env")
    assert mcp_credentials.minimal_credentials(write_source(tmp_path))["user_token"] == USER


def test_file_is_chowned_to_the_engine_user_and_read_only(
    tmp_path: Path, chowns: list[tuple[int, int]],
) -> None:
    directory = tmp_path / "state" / "mcp-credentials"
    directory.parent.mkdir()
    written = mcp_credentials.write_minimal_file(directory, "abc", {"bot_token": BOT}, ENGINE_USER)
    assert chowns == [(4242, 4343)]
    assert stat.S_IMODE(written.stat().st_mode) == 0o400
    assert stat.S_IMODE(directory.stat().st_mode) & (stat.S_IWGRP | stat.S_IWOTH) == 0
    assert json.loads(written.read_text(encoding="utf-8")) == {"bot_token": BOT}
    assert [p.name for p in directory.iterdir()] == ["abc.json"]


def test_rewrite_replaces_the_content_and_leaves_no_temp_file(
    tmp_path: Path, chowns: list[tuple[int, int]],
) -> None:
    directory = tmp_path / "d"
    mcp_credentials.write_minimal_file(directory, "abc", {"bot_token": "old"}, ENGINE_USER)
    written = mcp_credentials.write_minimal_file(directory, "abc", {"bot_token": "new"}, ENGINE_USER)
    assert json.loads(written.read_text(encoding="utf-8")) == {"bot_token": "new"}
    assert [p.name for p in directory.iterdir()] == ["abc.json"]


def test_a_link_in_place_of_the_directory_is_refused(tmp_path: Path, chowns: list[tuple[int, int]]) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir()
    link = tmp_path / "d"
    link.symlink_to(real)
    with pytest.raises(ConfigError):
        mcp_credentials.write_minimal_file(link, "abc", {"bot_token": BOT}, ENGINE_USER)
    assert list(real.iterdir()) == []


def test_chown_failure_removes_the_temp_file_without_echoing_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, chowns: list[tuple[int, int]],
) -> None:
    def deny(fd: int, uid: int, gid: int) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(os, "fchown", deny)
    directory = tmp_path / "d"
    with pytest.raises(ConfigError) as caught:
        mcp_credentials.write_minimal_file(directory, "abc", {"bot_token": BOT}, ENGINE_USER)
    assert BOT not in str(caught.value)
    assert list(directory.iterdir()) == []


def test_unknown_engine_user_is_a_config_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def missing(user: str) -> Any:
        raise KeyError(user)

    monkeypatch.setattr(pwd, "getpwnam", missing)
    with pytest.raises(ConfigError):
        mcp_credentials.write_minimal_file(tmp_path / "d", "abc", {}, ENGINE_USER)


def test_process_env_points_the_variable_at_the_minimal_copy(
    tmp_path: Path, chowns: list[tuple[int, int]],
) -> None:
    source = write_source(tmp_path)
    profile = servers_profile(tmp_path, source)
    profile.paths.root.mkdir(parents=True)
    settings = RuntimeSettings().override({"engine_run_as": ENGINE_USER})
    env = ClaudeEngine(profile, settings).process_env(request(tools=ToolSelection.unrestricted()))
    var = secret_var(SERVER, "env", CREDENTIALS_FILE_ENV)
    copy = Path(env[var])
    assert copy != source
    assert copy.parent == profile.paths.root / mcp_credentials.MINIMAL_DIR_NAME
    assert json.loads(copy.read_text(encoding="utf-8")) == {
        "bot_token": BOT, "user_token": USER, "user_cookie": COOKIE,
    }
    assert APP not in copy.read_text(encoding="utf-8")
    assert chowns == [(4242, 4343)]


def test_without_run_as_the_original_path_is_kept(tmp_path: Path, chowns: list[tuple[int, int]]) -> None:
    source = write_source(tmp_path)
    profile = servers_profile(tmp_path, source)
    env = ClaudeEngine(profile, RuntimeSettings()).process_env(request(tools=ToolSelection.unrestricted()))
    assert env[secret_var(SERVER, "env", CREDENTIALS_FILE_ENV)] == str(source)
    assert chowns == []


def test_a_server_the_turn_did_not_attach_gets_no_copy(tmp_path: Path, chowns: list[tuple[int, int]]) -> None:
    profile = servers_profile(tmp_path, write_source(tmp_path))
    settings = RuntimeSettings().override({"engine_run_as": ENGINE_USER})
    env = ClaudeEngine(profile, settings).process_env(request(tools=ToolSelection.forbid_all()))
    assert env == {}
    assert chowns == []


def test_unreadable_source_fails_the_turn_not_the_bot(tmp_path: Path, chowns: list[tuple[int, int]]) -> None:
    profile = servers_profile(tmp_path, write_source(tmp_path, mode=0o644))
    settings = RuntimeSettings().override({"engine_run_as": ENGINE_USER})
    with pytest.raises(ConfigError):
        ClaudeEngine(profile, settings).process_env(request(tools=ToolSelection.unrestricted()))


def check_context(profile: Any, settings: dict[str, Any]) -> PreflightContext:
    object.__setattr__(profile, "settings_override", settings)
    return PreflightContext(profile=profile)


def test_check_is_silent_without_run_as(tmp_path: Path) -> None:
    profile = servers_profile(tmp_path, tmp_path / "absent.json")
    assert McpEngineCredentialsCheck().run(check_context(profile, {})).ok is True


def test_check_passes_when_the_source_has_a_bot_token(tmp_path: Path, chowns: list[tuple[int, int]]) -> None:
    profile = servers_profile(tmp_path, write_source(tmp_path))
    assert McpEngineCredentialsCheck().run(check_context(profile, {"engine_run_as": ENGINE_USER})).ok is True


def test_check_fails_boot_for_a_source_without_a_bot_token(tmp_path: Path, chowns: list[tuple[int, int]]) -> None:
    profile = servers_profile(tmp_path, write_source(tmp_path, {"user_token": USER}))
    result = McpEngineCredentialsCheck().run(check_context(profile, {"engine_run_as": ENGINE_USER}))
    assert result.ok is False
    assert result.fatal is True
    assert USER not in result.detail


def test_check_fails_boot_for_a_missing_source(tmp_path: Path, chowns: list[tuple[int, int]]) -> None:
    profile = servers_profile(tmp_path, tmp_path / "absent.json")
    result = McpEngineCredentialsCheck().run(check_context(profile, {"engine_run_as": ENGINE_USER}))
    assert (result.ok, result.fatal) == (False, True)


def test_check_warns_for_another_env_path_the_engine_user_cannot_read(
    tmp_path: Path, chowns: list[tuple[int, int]],
) -> None:
    secret = tmp_path / "other-secret"
    secret.write_text("x", encoding="utf-8")
    secret.chmod(0o600)
    profile = servers_profile(tmp_path, write_source(tmp_path), OTHER_FILE=str(secret))
    result = McpEngineCredentialsCheck().run(check_context(profile, {"engine_run_as": ENGINE_USER}))
    assert result.ok is False
    assert result.fatal is False
    assert "slack_readonly.OTHER_FILE" in result.detail


def test_check_accepts_another_env_path_the_engine_user_can_read(
    tmp_path: Path, chowns: list[tuple[int, int]],
) -> None:
    shared = tmp_path / "shared"
    shared.write_text("x", encoding="utf-8")
    shared.chmod(0o644)
    profile = servers_profile(tmp_path, write_source(tmp_path), OTHER_FILE=str(shared))
    assert McpEngineCredentialsCheck().run(check_context(profile, {"engine_run_as": ENGINE_USER})).ok is True
