"""Lookups the single-loop guard used to refuse, and the writes it must keep refusing."""

from __future__ import annotations

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import main_direct_guard

ENV = {"AGENT_DELEGATION": "lookup,handoff", "SCA_MAIN_DIRECT": "Read,Bash,mcp__slack_readonly__*"}


def _verdict(tool: str, tool_input: dict[str, str]) -> hookkit.GuardResult | None:
    return main_direct_guard.check(hookkit.Call({"tool_name": tool, "tool_input": tool_input}, ENV))


READS = [
    "gh run list --branch main --limit 12",
    "cd /repo && gh run view 123 --log-failed | tail -40",
    "launchctl list | grep -E 'agent|bridge'",
    "launchctl print gui/501/local.bot",
    "git stash list | head",
    "grep -v '^\\s*$' a.txt | grep -E '<[a-z]+>$'",
    "cat src/guard/restart_guard.py",
    "sed -n 40,105p src/core/pipeline_plan_prestart.py",
    'grep -rnE "plan_prestart|plan_start" --include=*.py src | head -70',
    "ls -d /Applications/* 2>/dev/null; plutil -p Info.plist | grep -E 'Scheme|=> \"x'",
    "curl -sL https://example.com/a | sed 's/<[^>]*>//g' | head -120",
    "git log -8 --format='%an <%ae>%n%B---' origin/main | head",
    "gh pr list --state merged --json number -q '.[]|select(.mergedAt>\"2026-01-01\")'",
    'gh issue list --search "closed:>=2026-01-01" --limit 100',
    "jq -rc 'select(.at>=17)|.ok' audit.jsonl",
    'gh pr checks 1 | grep -n -E "error|-->" | tail -30',
    'git grep -lniE "draft PR|gh issue create" origin/main -- src',
    'sqlite3 "file:/var/state.db?mode=ro" "select id from jobs where id>=316"',
    'sqlite3 -readonly /var/state.db "select id from jobs where id>3"',
    "find . -maxdepth 3 -name boot.json -exec cat {} \\; | head -30",
    "for b in a c; do find /tmp/$b -name x.json -exec cat {} + ; done",
    "date; git worktree list; grep 'restart' a.txt",
    "F=$(git ls-files | grep restart_guard | head -1); G=x; sed -n 1,5p a",
    "git merge-base --is-ancestor a b; pgrep -fl bot; grep 'a>b' c",
]

WRITES = [
    "gh run rerun 123",
    "gh run delete 123",
    "gh run cancel 123",
    "gh run download 123",
    "gh workflow run tests.yml",
    "launchctl kickstart -k gui/501/local.bot",
    "launchctl bootout gui/501/local.bot",
    "git stash",
    "git stash pop",
    "git stash drop",
    "./restart.sh",
    "systemctl restart bot",
    "cat restart_guard.py > copy.py",
    "cat a>out.txt",
    "grep x a.txt >> b.txt",
    "grep 'a' b | tee c.txt",
    "cat cmds.txt | grep 'rm -rf' | sh",
    "grep -h 'rm -rf x' a | xargs -0 bash -c",
    "cat list | grep 'rm x' | while read -r c; do $c; done",
    "cat $'\\'' ; rm -rf x #'",
    'grep "$(rm -rf x)" a',
    'cat "`rm -rf x`"',
    "git grep --open-files-in-pager='rm -f' TODO",
    "git grep --open-f='rm -f' TODO",
    "git grep -nO'rm -f' TODO",
    "git -c core.fsmonitor='rm -rf x; true' status",
    "git log --output='a > b'",
    "export GIT_EXTERNAL_DIFF='rm -f x'; git diff",
    "rg --pre 'rm -f' TODO",
    "sed -i 's/>//' a",
    'sqlite3 state.db "delete from jobs where id>3"',
    'sqlite3 -readonly -cmd ".shell rm -rf x" a.db "select 1"',
    'sqlite3 -readonly a.db "select 1" ".shell rm -rf x"',
    'sqlite3 -readonly a.db "select writefile(\'f\', \'> x\')"',
    'sqlite3 -readonly a.db "select 1; select 2>1"',
    "find . -name x -exec rm {} \\;",
    "find . -exec cat {} \\; -delete",
    "find . -exec cat {} \\; -fls /tmp/o",
    "find . -exec ./grep x {} \\;",
    "find . -exec cat {} \\; -exec rm {} \\;",
    "cat <<'E' > f\nx\nE",
    "echo 'rm -rf x' | sh",
    *(f"grep 'rm -rf x' a | {runner}" for runner in (
        "X=1 sh", "exec sh", "builtin eval", "(sh)", "{ sh; }", "python3", "perl", "node", "ruby", "fish",
        "stdbuf sh", "docker exec -i c sh", "crontab -", "at now", "sed e", "awk '{system($0)}'", "./run",
        "sqlite3 a.db", "curl -K -", "curl -sK- u", "curl --conf - u", "git apply",
        "F=x sh", "git worktree remove x",
    )),
]


@pytest.mark.parametrize("command", READS)
def test_the_main_runs_a_lookup(command: str) -> None:
    assert _verdict("Bash", {"command": command}) is None


@pytest.mark.parametrize("command", WRITES)
def test_a_write_stays_with_the_workers(command: str) -> None:
    assert _verdict("Bash", {"command": command}) is not None


def test_the_slack_message_read_is_a_lookup() -> None:
    assert _verdict("mcp__slack_readonly__slack_message_lookup", {"channel": "C1", "ts": "1.2"}) is None
