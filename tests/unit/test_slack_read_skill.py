"""The shared slack-read script takes everything from slack-read.json in the state directory."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from slack_cli_agent.engine.shared_skills import SHARED_SKILLS_DIR
from slack_cli_agent.guard.pretool import sleep_poll_guard

SCRIPT = SHARED_SKILLS_DIR / "slack-read" / "scripts" / "slackread.py"


def _run(state_dir: Path | None, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "SCA_STATE_DIR"}
    if state_dir is not None:
        env["SCA_STATE_DIR"] = str(state_dir)
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *args],
        capture_output=True, text=True, env=env, timeout=30,
    )


def _load():
    spec = importlib.util.spec_from_file_location("slackread_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_config(state_dir: Path, config: dict) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "slack-read.json").write_text(json.dumps(config), encoding="utf-8")


class TestNotConfigured:
    def test_no_state_dir_env(self) -> None:
        result = _run(None, "ws1", "auth")
        assert result.returncode != 0
        assert "설정 안 됨" in result.stderr

    def test_missing_config_file(self, tmp_path: Path) -> None:
        result = _run(tmp_path, "ws1", "auth")
        assert result.returncode != 0
        assert "설정 안 됨" in result.stderr

    def test_empty_workspaces(self, tmp_path: Path) -> None:
        _write_config(tmp_path, {"workspaces": {}})
        result = _run(tmp_path, "ws1", "auth")
        assert result.returncode != 0
        assert "설정 안 됨" in result.stderr

    def test_unlisted_workspace_is_rejected(self, tmp_path: Path) -> None:
        _write_config(tmp_path, {"workspaces": {"ws1": {"sessions_file": "/nope"}}})
        result = _run(tmp_path, "other", "auth")
        assert result.returncode != 0
        assert "invalid choice" in result.stderr

    def test_ask_without_ask_target(self, tmp_path: Path) -> None:
        _write_config(tmp_path, {"workspaces": {"ws1": {"sessions_file": "/nope"}}})
        result = _run(tmp_path, "ws1", "ask", "hello")
        assert result.returncode != 0
        assert "설정 안 됨" in result.stderr


class TestSessions:
    def test_reads_a_sessions_file(self, tmp_path: Path) -> None:
        sessions = tmp_path / "sessions.json"
        sessions.write_text(json.dumps({"ws1": {"xoxc": " c-value ", "xoxd": "d-value"}}), encoding="utf-8")
        module = _load()
        module.CONFIG.update({"workspaces": {"ws1": {"sessions_file": str(sessions)}}})
        assert module.creds("ws1") == ["c-value", "d-value"]

    def test_sessions_file_without_the_workspace(self, tmp_path: Path) -> None:
        sessions = tmp_path / "sessions.json"
        sessions.write_text(json.dumps({"other": {"xoxc": "a", "xoxd": "b"}}), encoding="utf-8")
        module = _load()
        module.CONFIG.update({"workspaces": {"ws1": {"sessions_file": str(sessions)}}})
        with pytest.raises(SystemExit):
            module.creds("ws1")

    def test_workspace_without_any_credential_source(self) -> None:
        module = _load()
        module.CONFIG.update({"workspaces": {"ws1": {}}})
        with pytest.raises(SystemExit):
            module.creds("ws1")

    def test_ask_target_is_read_from_config(self) -> None:
        module = _load()
        module.CONFIG.update({"workspaces": {"ws1": {}}, "ask_target": {
            "workspace": "ws1", "channel": "C1", "bot": "U1"}})
        target = module.ask_target()
        assert (target["ws"], target["channel"], target["bot"]) == ("ws1", "C1", "U1")


class TestReplyWait:
    def test_default_wait_stays_inside_the_foreground_limit(self) -> None:
        module = _load()
        module.CONFIG.update({"workspaces": {"ws1": {}}})
        args = module.build_parser().parse_args(["ws1", "wait", "1.2"])
        assert args.wait <= sleep_poll_guard.REPLY_WAIT_SECONDS

    def test_no_reply_points_to_watch(self, capsys: pytest.CaptureFixture[str]) -> None:
        module = _load()
        module.CONFIG.update({"workspaces": {"ws1": {}}, "ask_target": {
            "workspace": "ws1", "channel": "C1", "bot": "U1"}})
        module.bot_replies = lambda *_args: []
        assert module.wait_replies("ws1", "C1", "1.2", None, 0, 45) is False
        assert "[[WATCH" in capsys.readouterr().out
