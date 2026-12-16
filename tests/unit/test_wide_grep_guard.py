"""PreToolUse wide_grep_guard: a recursive grep over a whole log root is denied."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard.pretool import wide_grep_guard

HOME = os.path.expanduser("~")


def _bash(command: str, state_dir: Path, **extra: Any) -> tuple[dict[str, Any], dict[str, str]]:
    payload = {"tool_name": "Bash", "session_id": "wg", "tool_input": {"command": command, **extra}}
    return payload, {"SCA_STATE_DIR": str(state_dir)}


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    path = tmp_path / ".bot"
    path.mkdir()
    return path


@pytest.mark.parametrize("template", [
    "timeout 60 grep -rIl -i -E listen {state}/logs {state} 2>/dev/null | head",
    "grep -rl x {state}/",
    "grep --recursive x {state}",
    "rg -l x {state}",
    "cd /tmp && grep -rIl x ~/.claude/projects/-Users-Shared-bot-work | head",
    "grep -R x ~/.claude/projects",
])
def test_recursive_grep_over_a_log_root_is_denied(template: str, state_dir: Path) -> None:
    payload, env = _bash(template.format(state=state_dir), state_dir)
    result, proc = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env=env)
    assert proc.returncode == 0
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("template", [
    "grep -rl x {state}/logs",
    "grep -n x {state}/audit.jsonl",
    "grep -l x {state}/*.json",
    "rg x ~/.claude/projects/-Users-Shared-bot-work/abc.jsonl",
    "grep -r x src tests",
    "echo 'grep -r x {state}'",
    "cat > note.md <<'EOF'\ngrep -r x {state}\nEOF",
])
def test_narrow_or_inert_commands_pass(template: str, state_dir: Path) -> None:
    payload, env = _bash(template.format(state=state_dir), state_dir)
    result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env=env)
    assert result is None


def test_non_bash_tool_passes(state_dir: Path) -> None:
    payload = {"tool_name": "Grep", "session_id": "wg", "tool_input": {"pattern": "x", "path": str(state_dir)}}
    result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env={"SCA_STATE_DIR": str(state_dir)})
    assert result is None
