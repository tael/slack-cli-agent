"""Cap notice: a tool result that lands after a cap tells the main before it writes the next call."""

from __future__ import annotations

import io
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.engine.guard_hooks import guard_hook_settings
from slack_cli_agent.guard.delegation import AGENT_DELEGATION_ENV
from slack_cli_agent.guard.posttool import cap_notice
from slack_cli_agent.guard.pretool import agent_cap
from slack_cli_agent.guard.pretool.turn_budget import BG_DISABLED_ENV

DELEGATING = {AGENT_DELEGATION_ENV: "1"}
WAITED_ON = {**DELEGATING, BG_DISABLED_ENV: "1"}
ELAPSED = agent_cap.DEEP_CAPS.elapsed_sec


def _data(tmp_path: Path, age_sec: float, tokens: int = 1000) -> dict[str, Any]:
    started = (datetime.now(UTC) - timedelta(seconds=age_sec)).isoformat()
    path = tmp_path / "s.jsonl"
    rows = [
        {"type": "user", "timestamp": started, "message": {"role": "user", "content": "고쳐줘"}},
        {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": tokens}, "content": []}},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return {"tool_name": "Bash", "tool_input": {"command": "ls"}, "transcript_path": str(path), "tool_use_id": "t1"}


def test_a_result_past_the_elapsed_cap_says_to_answer_now(tmp_path: Path) -> None:
    text = cap_notice.context_for(_data(tmp_path, ELAPSED + 8), DELEGATING)

    assert f"상한 {ELAPSED}초" in text
    assert "최종 답" in text and "[[CONTINUE]]" in text


def test_inside_the_token_reserve_there_is_no_continue_line(tmp_path: Path) -> None:
    cap = agent_cap.DEEP_CAPS.main_tokens
    text = cap_notice.context_for(_data(tmp_path, 0, cap - agent_cap.finish_reserve(cap) + 1), DELEGATING)

    assert "최종 답" in text and "[[CONTINUE]]" not in text


def test_under_the_caps_nothing_is_added(tmp_path: Path) -> None:
    assert cap_notice.context_for(_data(tmp_path, 10), DELEGATING) == ""


def test_a_result_shortly_before_the_elapsed_cap_says_how_much_is_left(tmp_path: Path) -> None:
    text = cap_notice.context_for(_data(tmp_path, ELAPSED - 40), DELEGATING)

    assert re.search(r"(39|40)초 남", text)
    assert "긴" in text and "[[CONTINUE]]" in text


def test_the_last_fraction_of_a_second_still_gets_the_notice(tmp_path: Path) -> None:
    assert "1초 남" in cap_notice.context_for(_data(tmp_path, ELAPSED - 0.5), DELEGATING)


def test_a_workers_result_shortly_before_the_cap_says_how_long_its_caller_can_wait(tmp_path: Path) -> None:
    data = {**_data(tmp_path, ELAPSED - 40), "agent_id": "a1"}
    text = cap_notice.context_for(data, WAITED_ON)

    assert re.search(r"(39|40)초 남", text)
    assert "반환" in text and "[[CONTINUE]]" not in text


def test_a_workers_result_past_the_cap_says_to_return_now(tmp_path: Path) -> None:
    data = {**_data(tmp_path, ELAPSED + 8), "agent_id": "a1"}
    text = cap_notice.context_for(data, WAITED_ON)

    assert f"상한 {ELAPSED}초" in text
    assert "바로 반환" in text and "[[CONTINUE]]" not in text


def test_a_workers_result_well_before_the_cap_gets_nothing(tmp_path: Path) -> None:
    data = {**_data(tmp_path, 10), "agent_id": "a1"}

    assert cap_notice.context_for(data, WAITED_ON) == ""


def test_a_worker_nobody_waits_for_gets_nothing(tmp_path: Path) -> None:
    data = {**_data(tmp_path, ELAPSED + 8), "agent_id": "a1"}

    assert cap_notice.context_for(data, DELEGATING) == ""


def test_the_mains_token_cap_does_not_stop_its_worker(tmp_path: Path) -> None:
    data = {**_data(tmp_path, 10, agent_cap.DEEP_CAPS.main_tokens + 1), "agent_id": "a1"}

    assert cap_notice.context_for(data, WAITED_ON) == ""


@pytest.mark.parametrize("env", [{},{**DELEGATING, "SCA_VERIFY_NESTED": "1"}])
def test_a_turn_the_main_guard_does_not_cap_gets_nothing(tmp_path: Path, env: dict[str, str]) -> None:
    assert cap_notice.context_for(_data(tmp_path, ELAPSED + 8), env) == ""


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure"])
def test_main_answers_under_the_event_that_called_it(
    tmp_path: Path, event: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(AGENT_DELEGATION_ENV, "1")
    monkeypatch.delenv("SCA_VERIFY_NESTED", raising=False)
    data = {**_data(tmp_path, ELAPSED + 8), "hook_event_name": event}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(data)))

    assert cap_notice.main() == 0

    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["hookEventName"] == event and "최종 답" in out["additionalContext"]


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure"])
def test_the_hook_is_registered_for_successful_and_failed_calls(event: str) -> None:
    commands = [hook["command"] for group in guard_hook_settings()["hooks"][event] for hook in group["hooks"]]

    assert any(str(cap_notice.HOOK_SCRIPT) in command for command in commands)
