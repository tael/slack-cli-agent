"""PreToolUse glob_nomatch_guard: an unmatched glob and a command kept in a variable run in zsh."""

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


class TestCommandInVariable:
    @pytest.mark.parametrize("command", [
        'B="python3 -I x.py"; $B search a; $B search b',
        'cd /tmp && S="ssh -o BatchMode=yes host"\n$S uptime',
        "R='node x.mjs'; for h in a b; do ${R} open $h; done",
        'V="bash run.sh --vm"; printf x | $V cat; timeout 120 $V ls',
        'P="ssh host"; [ "$($P cat f)" = x ]',
        'U="python3 -I x.py"; env -u SCA_X $U a.png',
        'U="python3 -I x.py"; env -i A=1 timeout 40 $U a.png',
    ])
    def test_multiword_variable_run_as_program_is_rewritten(self, command: str) -> None:
        assert _rewritten(command) == guard.SPLIT_PREFIX + command

    @pytest.mark.parametrize("command", [
        'F="my file.txt"; cat $F',
        'B="python3"; $B x.py',
        'B="a b"; "$B" run',
        '$B run',
        'F="a b"; env -u SCA_X cat $F',
        'B="echo a"; ${=B} b',
        'setopt sh_word_split; B="echo a"; $B b',
    ])
    def test_other_variables_are_untouched(self, command: str) -> None:
        assert _rewritten(command) is None

    def test_both_fixes_apply_together(self) -> None:
        command = 'B="ls -d"; $B *.none'
        assert _rewritten(command) == guard.PREFIX + guard.SPLIT_PREFIX + command


class TestFunctionDefinition:
    @pytest.mark.parametrize("command", [
        "python3 -c 'def main(): pass'",
        'echo "g(){ :; }"',
        "ls # call g() {",
        "x=$(date); echo $((1 + (2)))",
        "arr=(); echo ok",
    ])
    def test_text_that_is_not_a_definition_is_untouched(self, command: str) -> None:
        assert _rewritten(command) is None

    def test_apostrophe_in_a_comment_does_not_hide_a_definition(self) -> None:
        rewritten = _rewritten("# don't\ng(){ :; }")
        assert rewritten is not None
        assert "unalias g " in rewritten


class TestOpenStdin:
    @pytest.mark.parametrize("command", [
        "cat > /dev/null; python3 -c 'print(1 <= 2)'",
        "cat > f <<'EOF'\n*.yaml\nEOF",
        "cat > run.sh <<'EOF'\nB=\"echo a\"\n$B b\nEOF",
        "cat > f.sh <<'EOF'\ng(){ :; }\nEOF",
        "sort < names.txt",
    ])
    def test_command_with_a_less_than_sign_gets_only_its_stdin_closed(self, command: str) -> None:
        assert _rewritten(command) == guard.STDIN_PREFIX + command

    def test_closing_stdin_adds_no_note(self) -> None:
        result, _ = run_hook(guard.HOOK_SCRIPT, _bash("sort < names.txt"))
        assert result is not None
        assert "additionalContext" not in result["hookSpecificOutput"]

    def test_already_closed_stdin_is_untouched(self) -> None:
        assert _rewritten(guard.STDIN_PREFIX + "sort < names.txt") is None

    def test_closes_stdin_before_the_other_fixes(self) -> None:
        command = "ls *.none; sort < names.txt"
        assert _rewritten(command) == guard.STDIN_PREFIX + guard.PREFIX + command
