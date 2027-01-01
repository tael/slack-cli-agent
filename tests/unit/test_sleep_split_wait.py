"""PreToolUse sleep_poll_guard: a wait split into short sleeps over several calls is denied."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import sleep_poll_guard

POLL = "sleep 29; curl -s localhost/review"


def _rows(commands: list[str], result: str = "0 review.md", background: bool = False) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [{"type": "user", "message": {"content": "리뷰 결과를 대조한다"}}]
    for index, command in enumerate(commands):
        use_id = f"t{index}"
        tool_input = {"command": command, "run_in_background": background}
        rows.append({"type": "assistant", "message": {"id": f"m{index}", "content": [
            {"type": "tool_use", "id": use_id, "name": "Bash", "input": tool_input}]}})
        rows.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": use_id, "content": result}]}})
    return rows


def _write(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")


def _rule(session: Path, command: str, agent_id: str = "", use_id: str = "now") -> str:
    data = {"tool_name": "Bash", "tool_input": {"command": command}, "transcript_path": str(session),
            "tool_use_id": use_id}
    if agent_id:
        data |= {"agent_id": agent_id, "agent_type": "handoff"}
    result = sleep_poll_guard.check(hookkit.Call(data, env={}))
    return result.rule_id if result and result.deny else ""


@pytest.mark.parametrize("agent_id", ["", "a1"])
def test_a_wait_split_over_calls_is_denied_once_the_total_is_spent(tmp_path: Path, agent_id: str) -> None:
    session = tmp_path / "s.jsonl"
    own = tmp_path / "s" / "subagents" / "agent-a1.jsonl" if agent_id else session
    _write(session, _rows([]))
    _write(own, _rows([POLL]))
    assert _rule(session, POLL, agent_id) == ""
    _write(own, _rows([POLL, "sleep 25; date"]))
    assert _rule(session, POLL, agent_id) == "split_wait"
    assert _rule(session, "sleep 2; curl -s localhost", agent_id) == ""
    assert _rule(session, "wc -c /tmp/review.md", agent_id) == ""


def test_a_worker_is_not_charged_for_the_waits_of_the_main(tmp_path: Path) -> None:
    session = tmp_path / "s.jsonl"
    _write(session, _rows([POLL, POLL]))
    _write(tmp_path / "s" / "subagents" / "agent-a1.jsonl", _rows([]))
    assert _rule(session, POLL, "a1") == ""


def test_a_new_request_starts_a_new_total(tmp_path: Path) -> None:
    session = tmp_path / "s.jsonl"
    _write(session, _rows([POLL, POLL]) + _rows([]))
    assert _rule(session, POLL) == ""


def test_calls_that_did_not_hold_the_turn_are_not_counted(tmp_path: Path) -> None:
    session = tmp_path / "s.jsonl"
    _write(session, _rows([POLL] * 3, result="PreToolUse:Bash hook error: 거부"))
    assert _rule(session, POLL) == ""
    _write(session, _rows([POLL] * 3, background=True))
    assert _rule(session, POLL) == ""
    _write(session, _rows(["(sleep 29; date) > o 2>&1 &", "nohup sh -c 'sleep 29; date' &", "sleep 29 &"]))
    assert _rule(session, POLL) == ""


def test_one_command_with_several_sleeps_is_a_long_sleep_not_a_split_wait(tmp_path: Path) -> None:
    session = tmp_path / "s.jsonl"
    _write(session, _rows([]))
    assert _rule(session, "sleep 25; a; sleep 25; b; sleep 25; c") == "long_sleep"


def test_the_call_itself_is_not_counted_twice(tmp_path: Path) -> None:
    session = tmp_path / "s.jsonl"
    _write(session, _rows([POLL, POLL]))
    assert _rule(session, POLL, use_id="t1") == ""


def test_the_reason_tells_a_worker_to_return_and_the_main_to_watch() -> None:
    assert "반환" in sleep_poll_guard.SPLIT_WAIT_REASON and "[[WATCH" in sleep_poll_guard.SPLIT_WAIT_REASON


def test_a_sleep_dropped_before_a_ci_query_is_not_charged(tmp_path: Path) -> None:
    session = tmp_path / "s.jsonl"
    _write(session, _rows(["sleep 25; gh pr checks 3", "sleep 28; gh run view 9"]))
    assert _rule(session, POLL) == ""


def _checked(session: Path, command: str) -> hookkit.GuardResult | None:
    data = {"tool_name": "Bash", "tool_input": {"command": command}, "transcript_path": str(session),
            "tool_use_id": "now"}
    return sleep_poll_guard.check(hookkit.Call(data, env={}))


@pytest.mark.parametrize(("command", "changed"), [
    ("sleep 28; tail -45 job.out; date +%T", "sleep 0; tail -45 job.out; date +%T"),
    ("git commit -qam x && git push -q; sleep 25; grep -E 'a|b' job.out | cut -c1-9",
     "git commit -qam x && git push -q; sleep 0; grep -E 'a|b' job.out | cut -c1-9"),
])
def test_a_split_wait_followed_only_by_reads_runs_without_the_sleep(
    tmp_path: Path, command: str, changed: str,
) -> None:
    session = tmp_path / "s.jsonl"
    _write(session, _rows([POLL, POLL]))
    result = _checked(session, command)
    assert result is not None and not result.deny
    assert result.updated_input == {"command": changed}
    assert "[[WATCH" in (result.context or "")


@pytest.mark.parametrize("command", [
    "sleep 28; tail job.out; git push",
    "sleep 28; tail job.out > copy.txt",
    "sleep 28; python3 - <<'E'\nprint(1)\nE",
    "for f in a b; do sleep 15; cat $f; done",
])
def test_a_split_wait_followed_by_other_steps_is_still_denied(tmp_path: Path, command: str) -> None:
    session = tmp_path / "s.jsonl"
    _write(session, _rows([POLL, POLL]))
    assert _rule(session, command) == "split_wait"


def test_a_dropped_split_sleep_is_not_charged(tmp_path: Path) -> None:
    session = tmp_path / "s.jsonl"
    _write(session, _rows(["sleep 28; cat a", "sleep 20; cat a", "sleep 28; cat a"]))
    assert _rule(session, "sleep 12; curl -s localhost") == ""
