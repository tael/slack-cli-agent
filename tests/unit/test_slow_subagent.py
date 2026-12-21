"""Slow subagent record: a call over the limit is logged, one at or under it is not."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from slack_cli_agent.engine.guard_hooks import guard_hook_settings
from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.posttool import slow_subagent

ENV_KEY = hookkit.STATE_DIR_ENV
LIMIT_MS = int(slow_subagent.SLOW_SUBAGENT_SEC * 1000)


def _call(tmp_path: Path, duration_ms: object, tool: str = "Agent") -> dict[str, object] | None:
    data = {
        "tool_name": tool,
        "tool_input": {"subagent_type": "lookup"},
        "tool_response": {"totalDurationMs": duration_ms},
        "session_id": "s1",
    }
    return slow_subagent.handle(data, {ENV_KEY: str(tmp_path)}, clock=lambda: 0.0)


def _rows(tmp_path: Path) -> list[dict[str, object]]:
    path = tmp_path / slow_subagent.SLOW_LOG_FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_a_call_over_the_limit_leaves_a_warning_row(tmp_path: Path) -> None:
    assert _call(tmp_path, LIMIT_MS + 1) is not None
    (row,) = _rows(tmp_path)
    assert row["agent_type"] == "lookup"
    assert row["duration_sec"] == 120.0
    assert "서브에이전트" in str(row["warning"])


@pytest.mark.parametrize("duration_ms", [LIMIT_MS, LIMIT_MS - 1, 0, None, "x", True])
def test_a_call_at_or_under_the_limit_or_without_a_duration_leaves_nothing(
    tmp_path: Path, duration_ms: object,
) -> None:
    assert _call(tmp_path, duration_ms) is None
    assert _rows(tmp_path) == []


def test_other_tools_are_ignored(tmp_path: Path) -> None:
    assert _call(tmp_path, LIMIT_MS * 3, tool="Bash") is None
    assert _rows(tmp_path) == []


def test_the_task_tool_name_counts_too(tmp_path: Path) -> None:
    assert _call(tmp_path, LIMIT_MS * 2, tool="Task") is not None


def test_the_hook_is_registered_for_every_tool_result() -> None:
    commands = [
        hook["command"]
        for group in guard_hook_settings()["hooks"]["PostToolUse"]
        for hook in group["hooks"]
    ]
    assert any(str(slow_subagent.HOOK_SCRIPT) in command for command in commands)
