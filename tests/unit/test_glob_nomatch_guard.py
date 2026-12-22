"""PreToolUse glob_nomatch_guard: an unmatched glob reaches the command instead of aborting zsh."""

from __future__ import annotations

from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard.pretool import glob_nomatch_guard as guard


def _bash(command: str) -> dict[str, Any]:
    return {"tool_name": "Bash", "session_id": "gn", "tool_input": {"command": command}}


def _rewritten(command: str) -> str | None:
    result, proc = run_hook(guard.HOOK_SCRIPT, _bash(command))
    assert proc.returncode == 0
    if result is None:
        return None
    return str(result["hookSpecificOutput"]["updatedInput"]["command"])


class TestDetection:
    @pytest.mark.parametrize("command", [
        "ls *.yaml",
        "grep -r x --include=*.py .",
        "ls dir/file?.txt",
        "ls file[0-9].txt",
        'echo "a" *.md',
    ])
    def test_unquoted_glob_is_rewritten(self, command: str) -> None:
        assert _rewritten(command) == guard.PREFIX + command

    @pytest.mark.parametrize("command", [
        "ls",
        "ls '*.yaml'",
        'grep -r "*.py" .',
        r"ls \*.yaml",
        "echo $?",
        "[ -f x ] && echo ok",
        "cat > f <<'EOF'\n*.yaml\nEOF",
        "setopt nonomatch; ls *.yaml",
        "ls *.yaml(N)",
    ])
    def test_other_commands_are_untouched(self, command: str) -> None:
        assert _rewritten(command) is None

    def test_non_bash_tool_is_ignored(self) -> None:
        payload = {"tool_name": "Read", "session_id": "gn", "tool_input": {"command": "*"}}
        result, _ = run_hook(guard.HOOK_SCRIPT, payload)
        assert result is None

    def test_other_tool_input_fields_survive(self) -> None:
        payload = _bash("ls *.yaml")
        payload["tool_input"]["timeout"] = 5000
        result, _ = run_hook(guard.HOOK_SCRIPT, payload)
        assert result is not None
        assert result["hookSpecificOutput"]["updatedInput"]["timeout"] == 5000
