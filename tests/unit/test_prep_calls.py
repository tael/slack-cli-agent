"""How much a turn looked around before its first real action, from the recorded tool calls."""

from __future__ import annotations

import importlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.observability.prep_calls import Prep, format_prep, is_action, measure_prep

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
tool = importlib.import_module("turn_prep")

BEGIN = 1_800_000_000.0
Row = tuple[float, dict[str, Any]]


def _call(sec: float, message: str, name: str, **given: str) -> list[Row]:
    call_id = f"{message}-{sec}-{name}"
    use = {"type": "tool_use", "id": call_id, "name": name, "input": given}
    result = {"type": "tool_result", "tool_use_id": call_id, "content": "secret-body"}
    return [
        (BEGIN + sec, {"type": "assistant", "cwd": "/w", "message": {"id": message, "content": [use]}}),
        (BEGIN + sec + 1, {"type": "user", "message": {"content": [result]}}),
    ]


def _bash(sec: float, message: str, command: str) -> list[Row]:
    return _call(sec, message, "Bash", command=command)


def test_lookups_before_the_first_action_are_counted_by_response() -> None:
    lines = [
        *_call(5, "m1", "Read", file_path="/repo/a.py"),
        *_bash(6, "m1", "git log --oneline | head -3"),
        *_call(20, "m2", "Read", file_path="/repo/a.py"),
        *_call(40, "m3", "Grep", pattern="x"),
        *_call(41, "m3", "Edit", file_path="/repo/a.py"),
        *_call(60, "m4", "Read", file_path="/repo/b.py"),
    ]
    assert measure_prep(lines, BEGIN) == Prep(calls=3, round_trips=2, sec=41, repeated=1, unrelated=0, acted=True)


def test_a_turn_without_an_action_is_told_apart_and_shows_no_input() -> None:
    prep = measure_prep(_call(5, "m1", "Read", file_path="/repo/secret.py"), BEGIN)
    assert prep == Prep(calls=1, round_trips=1, sec=6, repeated=0, unrelated=0, acted=False)
    assert format_prep(prep) == "조회 턴, 도구 1회·왕복 1회·6초, 중복 열람 0회, 무관 탐색 0회"
    assert measure_prep([], BEGIN) is None


@pytest.mark.parametrize(("command", "acts"), [
    ("cd /repo && git fetch -q && git log -3 | head", False),
    ("for f in a b; do cat $f 2>/dev/null; done", False),
    ("gh pr view 3 --json state", False),
    ("gh api repos/a/b/pulls", False),
    ("curl -s https://a.example", False),
    ("python3 - <<'E'\nprint(1)\nE", False),
    ('D="$(mktemp -d)"; echo "$(date) x"', False),
    ("command -v codex; codex --version", False),
    ("git commit -m x", True),
    ("git worktree add ../b", True),
    ("gh pr create --fill", True),
    ("gh api -X POST repos/a/b/issues", True),
    ("curl -d x=1 https://a.example", True),
    ("uv run pytest tests/unit", True),
    ("python3 tools/send.py", True),
])
def test_bash_acts_when_it_writes_sends_or_runs_something(command: str, acts: bool) -> None:
    assert is_action("Bash", {"command": command}) is acts


def test_mcp_calls_act_by_their_verb() -> None:
    assert is_action("mcp__slack__slack_post_message", {})
    assert not is_action("mcp__slack__slack_channel_history", {})


def test_unrelated_lookups_need_a_request_that_names_its_target() -> None:
    lines = [
        *_bash(1, "m1", "ls /srv/other"),
        *_bash(2, "m1", "ls /srv/repo/src"),
        *_call(3, "m1", "Read", file_path="/srv/.bot/memory/note.md"),
    ]

    def unrelated(request: str) -> int:
        prep = measure_prep(lines, BEGIN, request)
        assert prep is not None
        return prep.unrelated

    assert unrelated("/srv/repo 의 버그를 고쳐줘") == 2
    assert unrelated("버그를 고쳐줘") == 1
    assert unrelated("지난 기록을 찾아줘") == 0


def test_the_tool_reads_only_the_calls_of_the_turn(tmp_path: Path) -> None:
    rows = [*_call(-50, "m0", "Read", file_path="/repo/old.py"), *_call(5, "m1", "Read", file_path="/repo/a.py"),
            *_call(30, "m2", "Edit", file_path="/repo/a.py")]
    session = tmp_path / "p" / "s1.jsonl"
    session.parent.mkdir()
    session.write_text("".join(
        json.dumps({**row, "timestamp": datetime.fromtimestamp(at, UTC).isoformat()}) + "\n" for at, row in rows))
    turn = {"session_id": "s1", "at": BEGIN + 400, "elapsed": 400, "question": "고쳐줘"}
    assert tool.observation(turn, tmp_path) == "준비 도구 1회·왕복 1회·30초, 중복 열람 0회, 무관 탐색 0회"
    assert tool.observation({**turn, "session_id": "none"}, tmp_path) == ""
