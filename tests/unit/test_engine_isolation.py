"""Credential isolation: the token file loader and the engine run-as user."""

from __future__ import annotations

import os
import pwd
import shutil
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_engine import FakeCompleted, RecordingEngine, claude_profile, request

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine import isolation, stream
from slack_cli_agent.engine.claude_sdk import SdkTransport
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.engine.runner import EngineRunner
from slack_cli_agent.engine.stream_json import run_until_result
from slack_cli_agent.preflight.check import PreflightContext
from slack_cli_agent.preflight.isolation_checks import EngineIdentityCheck, OauthTokenFileCheck

TOKEN = "dummy-subscription-token-value"
STREAM_FORMAT = ["--output-format", "stream-json", "--verbose"]


def token_file(tmp_path: Path, mode: int = 0o600, content: str = TOKEN + "\n") -> Path:
    path = tmp_path / "token"
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)
    return path


def test_token_file_content_is_returned_stripped(tmp_path: Path) -> None:
    assert isolation.read_token_file(str(token_file(tmp_path))) == TOKEN


def test_owner_read_only_mode_is_accepted(tmp_path: Path) -> None:
    assert isolation.read_token_file(str(token_file(tmp_path, 0o400))) == TOKEN


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644, 0o660])
def test_group_or_world_access_is_refused_without_echoing_the_token(tmp_path: Path, mode: int) -> None:
    path = token_file(tmp_path, mode)
    with pytest.raises(ConfigError) as caught:
        isolation.read_token_file(str(path))
    assert TOKEN not in str(caught.value)


def test_relative_empty_missing_and_symlink_are_refused(tmp_path: Path) -> None:
    real = token_file(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(real)
    empty = tmp_path / "empty"
    empty.write_text("  \n", encoding="utf-8")
    empty.chmod(0o600)
    for bad in ("relative/token", str(link), str(empty), str(tmp_path / "absent")):
        with pytest.raises(ConfigError):
            isolation.read_token_file(bad)


def test_setting_wins_over_environment_fallback(tmp_path: Path) -> None:
    path = token_file(tmp_path)
    other = tmp_path / "other"
    assert isolation.configured_token_file(str(path), {isolation.OAUTH_TOKEN_FILE_ENV: str(other)}) == str(path)
    assert isolation.configured_token_file("", {isolation.OAUTH_TOKEN_FILE_ENV: str(other)}) == str(other)
    assert isolation.oauth_token_env("", {}) == {}


def run_turn(settings: RuntimeSettings, tmp_path: Path, source: dict[str, str]) -> tuple[list[Any], Any]:
    captured: list[Any] = []

    def fake_subprocess(cmd, cwd, timeout, env=None):
        captured.append(env)
        return FakeCompleted(stdout="답변", returncode=0)

    runner = EngineRunner(
        settings, subprocess_runner=fake_subprocess,
        environment_policy=ClaudeEnvironmentPolicy("test"), source_env=source,
    )
    response = runner.run(RecordingEngine(claude_profile(tmp_path), settings), request())
    return captured, response


def test_token_file_reaches_the_claude_child_only(tmp_path: Path) -> None:
    path = token_file(tmp_path)
    settings = RuntimeSettings().override({"claude_oauth_token_file": str(path)})
    captured, _ = run_turn(settings, tmp_path, {"PATH": "/bin"})
    assert captured[0][isolation.OAUTH_TOKEN_ENV] == TOKEN
    assert isolation.RUN_AS_ENV not in captured[0]


def test_no_token_file_leaves_the_environment_alone(tmp_path: Path) -> None:
    captured, _ = run_turn(RuntimeSettings(), tmp_path, {"PATH": "/bin"})
    assert isolation.OAUTH_TOKEN_ENV not in captured[0]


def test_unreadable_token_file_fails_the_turn_without_a_raise(tmp_path: Path) -> None:
    path = token_file(tmp_path, 0o644)
    settings = RuntimeSettings().override({"claude_oauth_token_file": str(path)})
    captured, response = run_turn(settings, tmp_path, {"PATH": "/bin"})
    assert captured == []
    assert response.ok is False
    assert TOKEN not in repr(response)


def test_run_as_marker_is_added_only_when_configured(tmp_path: Path) -> None:
    settings = RuntimeSettings().override({"engine_run_as": "dummy-engine"})
    captured, _ = run_turn(settings, tmp_path, {"PATH": "/bin"})
    assert captured[0][isolation.RUN_AS_ENV] == "dummy-engine"
    assert isolation.run_as_env("  ") == {}


def fake_account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(isolation, "run_as_problem", lambda user: "")
    monkeypatch.setattr(
        pwd, "getpwnam", lambda user: types.SimpleNamespace(pw_uid=4242, pw_gid=4343),
    )
    monkeypatch.setattr(shutil, "which", lambda name: "/dummy/bin/" + name)


def test_launch_form_without_marker_changes_nothing() -> None:
    argv, env = isolation.launch_form(["engine", "-p"], {"A": "1"})
    assert argv == ["engine", "-p"]
    assert env == {"A": "1"}
    assert isolation.launch_form(["engine"], None) == (["engine"], None)


def test_launch_form_prefixes_the_command_and_strips_the_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_account(monkeypatch)
    argv, env = isolation.launch_form(["engine", "-p"], {"A": "1", isolation.RUN_AS_ENV: "dummy-engine"})
    assert argv == [
        "/dummy/bin/setpriv", "--reuid=4242", "--regid=4343", "--init-groups", "--", "engine", "-p",
    ]
    assert env == {"A": "1"}


def test_launch_form_refuses_a_host_that_cannot_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(isolation, "run_as_problem", lambda user: "cannot")
    with pytest.raises(ConfigError):
        isolation.launch_form(["engine"], {isolation.RUN_AS_ENV: "dummy-engine"})


def _never_settled(_stdout: str) -> bool:
    return False


def _spawn_plain(cwd: Path, env: dict[str, str]) -> object:
    return stream.run_streaming(["engine"], str(cwd), 5, env)


def _spawn_stream_json(cwd: Path, env: dict[str, str]) -> object:
    return run_until_result(["engine"], str(cwd), 5, env, _never_settled)


def _spawn_sdk(cwd: Path, env: dict[str, str]) -> object:
    return SdkTransport(_never_settled).run(["engine", "-p", *STREAM_FORMAT, "--", "hello"], str(cwd), 5, env)


@pytest.mark.parametrize(
    ("spawn", "command"),
    [
        (_spawn_plain, ["engine"]),
        (_spawn_stream_json, ["engine"]),
        (_spawn_sdk, ["engine", *STREAM_FORMAT, "--input-format", "stream-json"]),
    ],
)
def test_every_transport_spawns_the_prefixed_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spawn: Callable[[Path, dict[str, str]], object],
    command: list[str],
) -> None:
    fake_account(monkeypatch)
    seen: dict[str, Any] = {}

    class Stop(Exception):
        pass

    def fake_popen(argv, **kwargs):
        seen.update(argv=argv, env=kwargs["env"])
        raise Stop

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    with pytest.raises(Stop):
        spawn(tmp_path, {isolation.RUN_AS_ENV: "dummy-engine"})
    assert seen["argv"][5:] == command
    assert seen["argv"][1] == "--reuid=4242"
    assert isolation.RUN_AS_ENV not in seen["env"]


@pytest.mark.parametrize(
    ("platform", "euid", "known", "tool", "expected"),
    [
        ("darwin", 0, True, True, "리눅스"),
        ("linux", 1000, True, True, "root"),
        ("linux", 0, False, True, "없다"),
        ("linux", 0, True, False, isolation.SETPRIV_BIN),
        ("linux", 0, True, True, ""),
    ],
)
def test_run_as_problem_names_the_missing_condition(
    monkeypatch: pytest.MonkeyPatch, platform: str, euid: int, known: bool, tool: bool, expected: str,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(os, "geteuid", lambda: euid)

    def getpwnam(user: str) -> object:
        if not known:
            raise KeyError(user)
        return types.SimpleNamespace(pw_uid=1, pw_gid=1)

    monkeypatch.setattr(pwd, "getpwnam", getpwnam)
    monkeypatch.setattr(shutil, "which", lambda name: "/dummy/bin/" + name if tool else None)
    problem = isolation.run_as_problem("dummy-engine")
    assert (expected in problem) if expected else (problem == "")


def context(tmp_path: Path, settings: dict[str, Any]) -> PreflightContext:
    profile = claude_profile(tmp_path)
    object.__setattr__(profile, "settings_override", settings)
    return PreflightContext(profile=profile)


def test_identity_check_warns_for_a_root_bot_with_a_credentials_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("slack_cli_agent.preflight.isolation_checks.sys.platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    ctx = context(tmp_path, {})
    ctx.profile.paths.credentials.parent.mkdir(parents=True, exist_ok=True)
    ctx.profile.paths.credentials.write_text("{}", encoding="utf-8")
    result = EngineIdentityCheck().run(ctx)
    assert result.ok is False
    assert result.fatal is False
    assert "engine_run_as" in result.detail


def test_identity_check_passes_for_a_non_root_bot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert EngineIdentityCheck().run(context(tmp_path, {})).ok is True


def test_identity_check_fails_boot_when_run_as_cannot_be_honored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(sys, "platform", "linux")
    result = EngineIdentityCheck().run(context(tmp_path, {"engine_run_as": "dummy-engine"}))
    assert result.ok is False
    assert result.fatal is True


def test_token_file_check_covers_unset_good_and_bad(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(isolation.OAUTH_TOKEN_FILE_ENV, raising=False)
    assert OauthTokenFileCheck().run(context(tmp_path, {})).ok is True
    good = token_file(tmp_path)
    assert OauthTokenFileCheck().run(context(tmp_path, {"claude_oauth_token_file": str(good)})).ok is True
    good.chmod(0o644)
    bad = OauthTokenFileCheck().run(context(tmp_path, {"claude_oauth_token_file": str(good)}))
    assert bad.ok is False
    assert TOKEN not in bad.detail
