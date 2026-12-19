"""The guard log carries enough evidence to judge a denial from the log alone."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from test_serial_read_guard import _assistant, _human, _singles, _write

from slack_cli_agent.guard import hookkit, plan_steps
from slack_cli_agent.guard.pretool import serial_read_guard, turn_budget, vendor_path_guard


def _read_log(state: Path) -> list[dict[str, Any]]:
    path = state / hookkit.GUARD_LOG_FILE
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _fixed_guard(result: hookkit.GuardResult) -> hookkit.Guard:
    return hookkit.Guard("g", lambda _call: result)


def test_deny_record_keeps_input_summary_hash_and_rule(tmp_path: Path) -> None:
    call = hookkit.Call(
        {"tool_name": "Bash", "tool_input": {"command": "ls -la", "timeout": 5}},
        {hookkit.STATE_DIR_ENV: str(tmp_path)},
    )
    hookkit.run_guards([_fixed_guard(hookkit.GuardResult(deny="no", rule_id="r1", match="count=6 limit=5"))], call)
    (row,) = _read_log(tmp_path)
    assert row["input_summary"] == "command=ls -la timeout=5"
    assert len(row["input_sha"]) == 12
    assert row["rule_id"] == "r1"
    assert row["match"] == "count=6 limit=5"


def test_rewrite_record_also_keeps_new_fields_and_drops_blank_fields(tmp_path: Path) -> None:
    call = hookkit.Call({"tool_name": "Bash", "tool_input": {"command": "x"}}, {hookkit.STATE_DIR_ENV: str(tmp_path)})
    result = hookkit.GuardResult(context="c", updated_input={"command": "y"})
    hookkit.run_guards([_fixed_guard(result)], call)
    (row,) = _read_log(tmp_path)
    assert row["decision"] == "rewrite"
    assert "input_summary" in row
    assert "rule_id" not in row
    assert "match" not in row


def test_summary_masks_secrets_and_truncates_to_300_chars() -> None:
    secrets = [
        "xoxb-1234567890-abcdefghij",
        "sk-abcdefghijklmnop",
        "ghp_abcdefghijklmnopqrstuv",
        "AKIAABCDEFGHIJKLMNOP",
        "abc.def.ghi123",
        "hunter2hunter2",
        "tok-value-123",
        "sec-value-456",
    ]
    command = (
        f"curl -H 'Authorization: Bearer {secrets[4]}' {secrets[0]} {secrets[1]} {secrets[2]} {secrets[3]} "
        f"password={secrets[5]} token={secrets[6]} secret={secrets[7]}"
    )
    summary = hookkit.summarize_input({"command": command})
    for secret in secrets:
        assert secret not in summary
    assert "password=***" in summary
    assert len(hookkit.summarize_input({"command": "a" * 1000})) == hookkit.INPUT_SUMMARY_CHARS


def test_match_also_masks_secrets(tmp_path: Path) -> None:
    call = hookkit.Call({"tool_name": "Bash", "tool_input": {"command": "x"}}, {hookkit.STATE_DIR_ENV: str(tmp_path)})
    hookkit.run_guards([_fixed_guard(hookkit.GuardResult(deny="no", match="token=abc123456"))], call)
    assert _read_log(tmp_path)[0]["match"] == "token=***"


def test_input_sha_is_independent_of_key_order() -> None:
    assert hookkit.input_sha({"a": 1, "b": 2}) == hookkit.input_sha({"b": 2, "a": 1})
    assert hookkit.input_sha({"a": 1}) != hookkit.input_sha({"a": 2})


def test_plan_steps_browser_script_returns_the_rule_and_surrounding_strings() -> None:
    call = hookkit.Call({
        "tool_name": "Write",
        "transcript_path": "/nonexistent/t.jsonl",
        "tool_input": {"file_path": "/tmp/run.py", "content": "import playwright\nprint(1)\n"},
    }, {})
    result = plan_steps.check(call)
    assert result is not None
    assert result.rule_id == "direct_browser_script"
    assert "import playwright" in result.match
    assert len(result.match) <= 80


def test_vendor_path_returns_the_rule_and_the_hit_path() -> None:
    call = hookkit.Call({"tool_name": "Grep", "tool_input": {"pattern": "x", "path": "/work/app/node_modules/x"}}, {})
    result = vendor_path_guard.check(call)
    assert result is not None
    assert result.rule_id == "vendored_path"
    assert "node_modules" in result.match
    assert len(result.match) <= 80


@pytest.mark.slow
def test_serial_read_guard_returns_counter_and_threshold(tmp_path: Path) -> None:
    transcript = tmp_path / "t.jsonl"
    new_use = ("tNew", "Read", {"file_path": "/new"})
    _write(transcript, [_human(), *_singles(9), _assistant("mNew", new_use)])
    call = hookkit.Call({
        "tool_name": "Read",
        "transcript_path": str(transcript),
        "tool_use_id": "tNew",
        "tool_input": {"file_path": "/new"},
    }, {})
    result = serial_read_guard.check(call)
    assert result is not None
    assert result.rule_id == "serial_read_run"
    assert result.match == "count=9 limit=9"


def test_turn_budget_returns_remaining_time_and_required_time() -> None:
    call = hookkit.Call(
        {"tool_name": "Bash", "tool_input": {"command": "sleep 1", "timeout": 90_000}},
        {"TURN_DEADLINE_MONO": str(time.monotonic() + 30), "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"},
    )
    denied = turn_budget.check(call)
    assert denied is not None
    assert denied.rule_id == "timeout_over_budget"
    assert denied.match.startswith("left=")
    assert denied.match.endswith("need=90s")
    clamp_call = hookkit.Call(
        {"tool_name": "Bash", "tool_input": {"command": "sleep 1", "timeout": 600_000}},
        {"TURN_DEADLINE_MONO": str(time.monotonic() + 160)},
    )
    clamped = turn_budget.check(clamp_call)
    assert clamped is not None
    assert clamped.rule_id == "timeout_clamp"
    assert clamped.match.endswith("need=600s")
