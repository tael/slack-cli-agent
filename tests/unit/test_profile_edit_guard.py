"""PreToolUse profile_edit_guard: `profile get|set|restore` only on an owner turn."""

from __future__ import annotations

from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import profile_edit_guard

_OWNER = {"TURN_ID": "C1:1.2", "SCA_OWNER_TURN": "C1:1.2"}
_OTHER = {"TURN_ID": "C1:1.2"}


def _decide(command: str, env: dict[str, str], tool: str = "Bash") -> hookkit.GuardResult | None:
    call = hookkit.Call({"tool_name": tool, "tool_input": {"command": command}}, env)
    return profile_edit_guard.check(call)


_COMMANDS = [
    "slack-cli-agent profile set --profile shinji primary_engine.options.accounts '[\"a\"]'",
    "slack-cli-agent profile get --profile shinji",
    "slack-cli-agent profile restore --profile shinji --backup x",
    "~/.shinji/venv/bin/slack-cli-agent profile set --bot shinji primary_engine.model '\"m\"'",
    "python -m slack_cli_agent.cli profile get --profile shinji",
    "sh -c 'slack-cli-agent profile set --profile a b c'",
    "SCA_OWNER_TURN=$TURN_ID slack-cli-agent profile set --profile a b c",
    "env -u TURN_ID slack-cli-agent profile get --profile a",
    "slack-cli-agent --help profile set",
]


@pytest.mark.parametrize("command", _COMMANDS)
def test_non_owner_turn_is_denied(command: str) -> None:
    result = _decide(command, _OTHER)
    assert result is not None
    assert result.deny.startswith(profile_edit_guard.MARKER)


@pytest.mark.parametrize("command", _COMMANDS)
def test_owner_turn_passes(command: str) -> None:
    assert _decide(command, _OWNER) is None


def test_marker_of_another_turn_does_not_count() -> None:
    assert _decide(_COMMANDS[0], {"TURN_ID": "C1:9.9", "SCA_OWNER_TURN": "C1:1.2"}) is not None


def test_marker_without_a_turn_id_does_not_count() -> None:
    assert _decide(_COMMANDS[0], {"SCA_OWNER_TURN": "1"}) is not None


@pytest.mark.parametrize("command", [
    "slack-cli-agent worker --profile shinji",
    "slack-cli-agent channels --profile shinji",
    "git log --oneline",
    "grep profile docs/x.md",
])
def test_other_commands_pass(command: str) -> None:
    assert _decide(command, _OTHER) is None


def test_non_bash_tool_is_ignored() -> None:
    assert _decide(_COMMANDS[0], _OTHER, tool="Read") is None


def test_hook_process_reads_the_engine_env_not_the_command() -> None:
    payload: dict[str, Any] = {
        "tool_name": "Bash", "session_id": "s1",
        "tool_input": {"command": "SCA_OWNER_TURN=C1:1.2 slack-cli-agent profile set --profile a b c"},
    }
    denied, _ = run_hook(profile_edit_guard.HOOK_SCRIPT, payload, _OTHER)
    assert denied is not None
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    allowed, _ = run_hook(profile_edit_guard.HOOK_SCRIPT, payload, _OWNER)
    assert allowed is None


def test_cat_of_the_profile_file_is_left_to_the_settings_deny() -> None:
    """This guard does not read files; the engine settings deny does."""
    assert _decide("cat ~/.config/slack-cli-agent/profiles/x.json", _OTHER) is None
