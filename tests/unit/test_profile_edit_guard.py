"""PreToolUse profile_edit_guard: `profile get|set|restore` only on an owner turn."""

from __future__ import annotations

from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import profile_edit_guard

_OWNER = {"TURN_ID": "C1:1.2", "SCA_OWNER_TURN": "C1:1.2"}
_OTHER = {"TURN_ID": "C1:1.2"}
_LISTED_BOT = {"TURN_ID": "C1:1.2", "SCA_PROFILE_EDIT_TURN": "C1:1.2"}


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
    "slack-cli-agent profile get --profile shinji primary_engine.model",
    "slack-cli-agent profile get --bot shinji settings.intake_ack",
    "slack-cli-agent profile get --profile=shinji --profile-dir /tmp/p primary_engine.model",
    "git log --oneline",
    "grep profile docs/x.md",
])
def test_other_commands_pass(command: str) -> None:
    assert _decide(command, _OTHER) is None


@pytest.mark.parametrize("command", [
    "slack-cli-agent profile get --profile shinji",
    "slack-cli-agent profile get --profile shinji --profile-dir /tmp/p",
    "slack-cli-agent profile get --profile shinji $KEY",
    (
        "slack-cli-agent profile get --profile shinji primary_engine.model"
        " && slack-cli-agent profile set --profile shinji a b"
    ),
])
def test_keyless_or_unsafe_get_stays_denied(command: str) -> None:
    result = _decide(command, _OTHER)
    assert result is not None
    assert result.deny.startswith(profile_edit_guard.MARKER)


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


_BYPASS_BASH = [
    "env -i PATH=/usr/bin /tmp/x.sh",
    "env -u TURN_ID /tmp/x.sh",
    "env -u BOT_PROFILE -u TURN_ID bash /tmp/x.sh",
    "env FOO=1 -i bash /tmp/x.sh",
    "unset TURN_ID BOT_PROFILE; bash /tmp/x.sh",
    "TURN_ID= bash /tmp/x.sh",
    "BOT_PROFILE=x bash /tmp/x.sh",
    "export SCA_OWNER_TURN=C1:1.2; bash /tmp/x.sh",
    "zsh -c \"$HOME/.shinji/venv/bin/slack-cli-agent $X\"",
    "bash -c 'slack-cli-agent --help \"${X}\" --bot a'",
    "bash -c 'slack-cli-agent $(cat /tmp/x)'",
    "bash -c 'slack-cli-agent `cat /tmp/x`'",
    "python3 -c 'import slack_cli_agent.profile_cli'",
    "python3 -c 'from slack_cli_agent.config import profile_edit; profile_edit.set_value()'",
    "eval \"slack-cli-agent $ARGS\"",
    "cat > /tmp/x.sh <<'EOF'\nslack-cli-agent profile set --profile a b c\nEOF",
]


@pytest.mark.parametrize("command", _BYPASS_BASH)
def test_bypass_forms_denied_on_non_owner_turn(command: str) -> None:
    result = _decide(command, _OTHER)
    assert result is not None
    assert result.deny.startswith(profile_edit_guard.MARKER)


@pytest.mark.parametrize("command", [
    "env | grep -i FOO",
    "env | sort | sed -i.bak s/a/b/ notes.txt",
    "env && grep -ri foo .",
    "env ; ls -i",
    "env \ngrep -i foo notes.txt",
    "env 2>&1 | grep -i foo",
    "env FOO='a|b' ls | grep -i foo",
    "bash -c 'env | grep -i foo'",
])
def test_flags_of_a_command_after_env_pass(command: str) -> None:
    assert _decide(command, _OTHER) is None


@pytest.mark.parametrize("command", [
    "env --ignore-environment bash /tmp/x.sh",
    "ls | env -i bash /tmp/x.sh",
    "env | env -u TURN_ID bash /tmp/x.sh",
    "env FOO='a|b' -i bash /tmp/x.sh",
    'env FOO="a;b" -u TURN_ID bash /tmp/x.sh',
    "env FOO=a\\;b -i bash /tmp/x.sh",
    "env FOO=1 \\\n  -i bash /tmp/x.sh",
    "env FOO=$(ls | wc -l) -i bash /tmp/x.sh",
    'env FOO="$(echo "a|b")" -i bash /tmp/x.sh',
    "env FOO=`ls | wc -l` -i bash /tmp/x.sh",
    "env FOO=${X:-a|b} -i bash /tmp/x.sh",
    "env 2>&1 -i bash /tmp/x.sh",
    "env &>/dev/null -i bash /tmp/x.sh",
    "env -S 'FOO=1 -i bash /tmp/x.sh'",
    'bash -c "env FOO=\\"a|b\\" -i bash /tmp/x.sh"',
])
def test_env_clearing_the_markers_is_tamper(command: str) -> None:
    result = _decide(command, _OTHER)
    assert result is not None
    assert result.rule_id == "marker_tamper"


def test_marker_tamper_denial_names_the_clause_to_drop() -> None:
    result = _decide("env -i HOME=$HOME sh -c 'node -v; python smoke.py'", _OTHER)
    assert result is not None
    assert result.rule_id == "marker_tamper"
    assert "`env -i`" in result.deny
    assert "빼고 다시 실행" in result.deny
    assert "다시 부르지 마라" not in result.deny


@pytest.mark.parametrize("command", _BYPASS_BASH)
def test_bypass_forms_pass_on_owner_turn(command: str) -> None:
    assert _decide(command, _OWNER) is None


@pytest.mark.parametrize("command", [
    "env",
    "env | grep PATH",
    "env FOO=1 ls",
    "printenv TURN_ID",
    "bash -c 'ls -la'",
    "sh -c 'git status'",
    "python3 -c 'print(1)'",
    "python -m pytest -q",
    "echo $TURN_ID",
    "unset FOO",
    "evaluate --x",
])
def test_unrelated_commands_pass(command: str) -> None:
    assert _decide(command, _OTHER) is None


@pytest.mark.parametrize("command", [
    "bash -c 'slack-cli-agent worker'",
    "python -m slack_cli_agent.cli worker",
    "bash -c 'slack-cli-agent sim --profile shinji hi'",
    "python3 -c \"import subprocess; subprocess.run(['slack-cli-agent','sim','--profile','shinji'])\"",
])
def test_indirect_run_of_another_subcommand_passes(command: str) -> None:
    assert _decide(command, _OTHER) is None


def _write(tool: str, **tool_input: Any) -> hookkit.Call:
    return hookkit.Call({"tool_name": tool, "tool_input": tool_input}, _OTHER)


def test_script_written_with_profile_command_is_denied() -> None:
    body = "#!/bin/sh\nexec ~/.shinji/venv/bin/slack-cli-agent profile set --profile a b c\n"
    assert profile_edit_guard.check(_write("Write", file_path="/tmp/x.sh", content=body)) is not None
    assert profile_edit_guard.check(_write("Edit", file_path="/tmp/x.sh", new_string=body)) is not None
    edits = [{"old_string": "a", "new_string": body}]
    assert profile_edit_guard.check(_write("MultiEdit", file_path="/tmp/x.sh", edits=edits)) is not None


def test_script_write_passes_on_owner_turn_and_when_unrelated() -> None:
    body = "slack-cli-agent profile get --profile a\n"
    owner = hookkit.Call({"tool_name": "Write", "tool_input": {"content": body}}, _OWNER)
    assert profile_edit_guard.check(owner) is None
    assert profile_edit_guard.check(_write("Write", file_path="/tmp/n.md", content="profile set notes")) is None
    assert profile_edit_guard.check(_write("Write", file_path="/tmp/n.sh", content="slack-cli-agent worker")) is None


# Program name appears only as a path segment; none of these runs it.
_PATH_SEGMENT_COMMANDS = [
    (
        "cd /work/slack-cli-agent && bd list --json --all 2>&1 | python3 -c \"import json,sys; "
        "d=json.load(sys.stdin); [print(i.get('id'),i.get('status'),i.get('created_at'),i.get('title')) "
        "for i in d if any(k in (i.get('title','')+i.get('description','')).lower() for k in ['레인','lane','"
    ),
    (
        "cd /work/slack-cli-agent && bd list --all --json 2>&1 | python3 -c \"import json,sys; "
        "d=json.load(sys.stdin); print(len(d)); [print(i.get('id'),i.get('status'),i.get('created_at'),"
        "i.get('title')) for i in d if any(k in (i.get('title','')+i.get('description','')).lower() for k in"
    ),
    (
        "cd /work/slack-cli-agent && bd list --all --json --limit 0 2>&1 | python3 -c \" import "
        "json,sys d=json.load(sys.stdin);print(len(d));print(json.dumps(d[0],ensure_ascii=False)[:700]); "
        "from collections import Counter;print(Counter(i['status'] for i in d))\"; cat /work/Jobs"
    ),
    (
        "cd /work/tools/pipeline-dashboard && cat README.md; ls tests; python3 -c \" import "
        "json,subprocess o=subprocess.run(['bd','list','--all','--json','--limit','0'],"
        "cwd='/work/Jobs/slack-cli-agent',capture_output=True,text=True) print(o.stderr[:200]) "
        "d=json.loads(o.stdout);"
    ),
]


_PATH_SEGMENT_COMMANDS.append(
    "python3 -c \"import os;print(os.getcwd())\"; cat /venv/lib/python3*/site-packages/*slack_cli_agent*.pth "
    "/venv/lib/python3*/site-packages/_editable*slack* 2>/dev/null | head -5"
)


_PATH_SEGMENT_COMMANDS += [
    "git -C /work/Jobs/slack-cli-agent log --oneline; python3 -I -c 'print(1)'",
    "ls /work/Jobs/slack-cli-agent 2>/dev/null; python3 -c 'print(1)'",
    "grep -rn x /work/src/slack_cli_agent --include=*.py; python3 -c 'print(1)'",
]


@pytest.mark.parametrize("command", _PATH_SEGMENT_COMMANDS)
def test_program_name_only_as_path_segment_is_not_an_invocation(command: str) -> None:
    assert _decide(command, _OTHER) is None


@pytest.mark.parametrize("command", [
    "slack-cli-agent profile set --profile a b c",
    "python3 -m slack_cli_agent profile get --profile a",
    "sh -c \"slack-cli-agent profile set --profile a b c\"",
    "python3 -c \"import subprocess; subprocess.run(['slack-cli-agent','profile','set'])\"",
    "cd /w/slack-cli-agent && python3 -c \"import subprocess; subprocess.run(['slack-cli-agent','profile','set'])\"",
    "python3 -c \"import subprocess; subprocess.run(['/opt/bin/slack-cli-agent','profile','set'])\"",
])
def test_real_bypass_variants_stay_denied(command: str) -> None:
    result = _decide(command, _OTHER)
    assert result is not None
    assert result.deny.startswith(profile_edit_guard.MARKER)


@pytest.mark.parametrize("command", _COMMANDS[:4])
def test_listed_bot_turn_passes(command: str) -> None:
    assert _decide(command, _LISTED_BOT) is None


@pytest.mark.parametrize("command", [
    *_COMMANDS[4:8], *_BYPASS_BASH[:-1], "SCA_PROFILE_EDIT_TURN=C1:1.2 bash /tmp/x.sh",
])
def test_listed_bot_turn_still_denies_dodges(command: str) -> None:
    assert _decide(command, _LISTED_BOT) is not None


def test_listed_bot_marker_of_another_turn_does_not_count() -> None:
    assert _decide(_COMMANDS[0], {"TURN_ID": "C1:9.9", "SCA_PROFILE_EDIT_TURN": "C1:1.2"}) is not None
