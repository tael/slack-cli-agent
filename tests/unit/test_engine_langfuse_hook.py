from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest
from test_engine import SETTINGS, claude_profile, request

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine import claude as claude_module
from slack_cli_agent.engine.claude import (
    NO_ATTRIBUTION_SETTINGS,
    ClaudeEngine,
)
from slack_cli_agent.engine.claude_settings import merge_settings
from slack_cli_agent.engine.guard_hooks import guard_hook_settings


@pytest.fixture(autouse=True)
def _reset_warning_record() -> None:
    claude_module._LANGFUSE_WARNED.clear()


def _hook_command(settings: dict[str, Any], event: str) -> list[str]:
    return [
        h["command"]
        for entry in settings.get("hooks", {}).get(event, [])
        for h in entry.get("hooks", [])
        if h.get("type") == "command"
    ]


def _engine(
    tmp_path: Path, langfuse_hook: str = "", base: dict[str, Any] | None = None
) -> ClaudeEngine:
    profile = claude_profile(tmp_path)
    path = profile.paths.engine_settings("claude")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(base or {"permissions": {"deny": ["공통"]}}), encoding="utf-8")
    runtime = SETTINGS.override({"langfuse_hook": langfuse_hook}) if langfuse_hook else SETTINGS
    return ClaudeEngine(profile, runtime)


def _fragment(engine: ClaudeEngine) -> dict[str, Any]:
    return engine._settings_value(request())


def _hook_file(tmp_path: Path) -> Path:
    hook_config = tmp_path / "hook.sh"
    hook_config.write_text("#!/bin/sh\n")
    return hook_config


def test_default_value_is_empty_string() -> None:
    assert RuntimeSettings().langfuse_hook == ""


def test_when_off_the_fragment_equals_the_current_output(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    base = {"permissions": {"deny": ["공통"]}}
    expected = merge_settings(base, guard_hook_settings(), NO_ATTRIBUTION_SETTINGS)
    with caplog.at_level(logging.WARNING):
        assert _fragment(_engine(tmp_path, base=base)) == expected
    assert not [r for r in caplog.records if "langfuse_hook" in r.getMessage()]


def test_on_and_file_present_gives_stop_and_sessionend_once_each(tmp_path: Path) -> None:
    hook_config = _hook_file(tmp_path)
    fragment = _fragment(_engine(tmp_path, str(hook_config)))
    assert _hook_command(fragment, "Stop").count(str(hook_config)) == 1
    assert _hook_command(fragment, "SessionEnd") == [str(hook_config)]


def test_on_but_file_missing_gives_no_hook_and_one_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing_path = str(tmp_path / "없음.sh")
    engine = _engine(tmp_path, missing_path)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            fragment = _fragment(engine)
    assert missing_path not in json.dumps(fragment)
    warning = [r for r in caplog.records if "langfuse_hook" in r.getMessage()]
    assert len(warning) == 1


def test_not_attached_again_if_already_in_ops_settings(tmp_path: Path) -> None:
    hook_config = _hook_file(tmp_path)
    item = [{"hooks": [{"type": "command", "command": str(hook_config), "timeout": 60}]}]
    base = {"hooks": {"Stop": item, "SessionEnd": item}}
    fragment = _fragment(_engine(tmp_path, str(hook_config), base))
    assert _hook_command(fragment, "Stop").count(str(hook_config)) == 1
    assert _hook_command(fragment, "SessionEnd").count(str(hook_config)) == 1


def test_a_tilde_path_resolves_to_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    hook_config = _hook_file(tmp_path)
    fragment = _fragment(_engine(tmp_path, "~/hook.sh"))
    assert _hook_command(fragment, "Stop").count(str(hook_config)) == 1
