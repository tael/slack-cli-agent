"""PreToolUse agent_cap: the main's Agent calls of one request are capped."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import agent_cap, dispatch, main_direct_guard, turn_budget

NOW = 1_000_000.0
MONO = 5_000.0
CAPS = agent_cap.DEEP_CAPS
BEFORE_CLOSING = CAPS.elapsed_sec - agent_cap.finish_reserve(CAPS.elapsed_sec) - 1


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(time, "monotonic", lambda: MONO)


def _stamp(age: float) -> str:
    return datetime.fromtimestamp(NOW - age, UTC).isoformat()


class _Turn:
    """A transcript on disk; the request came `age` seconds ago."""

    def __init__(self, tmp_path: Path, age: float = 0.0) -> None:
        self.path = tmp_path / "s.jsonl"
        self.records: list[dict[str, Any]] = [
            {"type": "user", "timestamp": _stamp(age), "message": {"role": "user", "content": "채널 설정 하나 바꿔줘"}},
        ]
        self._n = 0

    def agent(self, subagent: str = "analyst", denied: bool = False, sub_tokens: int = 0) -> None:
        self._n += 1
        tid = f"t{self._n}"
        self.records.append({"type": "assistant", "message": {"id": f"m{self._n}", "content": [
            {"type": "tool_use", "id": tid, "name": "Agent", "input": {"subagent_type": subagent}},
        ]}})
        text = "PreToolUse:Agent hook error: " + agent_cap.MARKER + " 거부" if denied else "결과"
        row: dict[str, Any] = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": tid, "content": text},
        ]}}
        if sub_tokens:
            row["toolUseResult"] = {"agentId": f"a{self._n}", "totalTokens": sub_tokens}
        self.records.append(row)

    def main_usage(self, tokens: int) -> None:
        self._n += 1
        self.records.append({"type": "assistant", "message": {
            "id": f"u{self._n}", "usage": {"input_tokens": tokens}, "content": [{"type": "text", "text": "x"}],
        }})

    def stop_feedback(self) -> None:
        self.records.append({"type": "user", "isMeta": True, "message": {"content": "Stop hook feedback: 다시"}})

    def check(self, subagent: str = "analyst", **data: Any) -> hookkit.GuardResult | None:
        self.path.write_text("\n".join(json.dumps(r) for r in self.records), encoding="utf-8")
        payload = {
            "tool_name": "Agent", "transcript_path": str(self.path), "tool_use_id": "new",
            "tool_input": {"subagent_type": subagent}, **data,
        }
        return agent_cap.check(hookkit.Call(payload, {}))


class TestMachineSleep:
    """Time the machine slept after the engine stamped the turn's deadlines is not elapsed time."""

    AWAKE = 80.0
    SLEPT = 1_005.0

    def _env(self, age: float, slept: float) -> dict[str, str]:
        timeout = 900.0
        return {
            "AGENT_DELEGATION": "lookup", "SCA_MAIN_DIRECT": "Bash,Write",
            "TURN_DEADLINE": str(NOW - age + timeout),
            "TURN_DEADLINE_MONO": str(MONO - (age - slept) + timeout),
        }

    def _call(self, tmp_path: Path, tool: str, age: float, slept: float, began: float | None = None) -> hookkit.Call:
        turn = _Turn(tmp_path, age=age)
        if began is not None:
            turn.records.append({"type": "user", "timestamp": _stamp(age - began), "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t0", "content": "결과"},
            ]}})
        turn.path.write_text("\n".join(json.dumps(r) for r in turn.records), encoding="utf-8")
        command = {"command": "git status"} if tool == "Bash" else {"file_path": "/a.txt", "content": "x"}
        data = {"tool_name": tool, "transcript_path": str(turn.path), "tool_use_id": "new", "tool_input": command}
        return hookkit.Call(data, self._env(age, slept))

    def test_a_call_after_waking_within_the_cap_passes(self, tmp_path: Path) -> None:
        call = self._call(tmp_path, "Bash", self.AWAKE + self.SLEPT, self.SLEPT)
        assert main_direct_guard.check(call) is None
        assert agent_cap.request_time_left(call) == (CAPS.elapsed_sec - self.AWAKE, CAPS.elapsed_sec)

    def test_the_awake_time_over_the_cap_still_denies(self, tmp_path: Path) -> None:
        awake = CAPS.elapsed_sec + 6
        result = main_direct_guard.check(self._call(tmp_path, "Bash", awake + self.SLEPT, self.SLEPT))
        assert result is not None and f"{awake}초 경과" in str(result.deny)

    def test_the_same_age_without_sleep_still_denies(self, tmp_path: Path) -> None:
        assert main_direct_guard.check(self._call(tmp_path, "Bash", self.AWAKE + self.SLEPT, 0.0)) is not None

    @pytest.mark.parametrize(("left_at_start", "saved"), [(10, True), (-3, False)])
    def test_a_late_write_is_judged_by_awake_time(self, tmp_path: Path, left_at_start: int, saved: bool) -> None:
        age = CAPS.elapsed_sec + 6 + self.SLEPT
        began = CAPS.elapsed_sec - left_at_start + self.SLEPT
        assert (main_direct_guard.check(self._call(tmp_path, "Write", age, self.SLEPT, began)) is None) is saved

    @pytest.mark.parametrize("env", [
        {}, {"TURN_DEADLINE": str(NOW)}, {"TURN_DEADLINE_MONO": str(MONO)},
        {"TURN_DEADLINE": "x", "TURN_DEADLINE_MONO": str(MONO)},
        {"TURN_DEADLINE": str(NOW + 60), "TURN_DEADLINE_MONO": str(MONO)},
    ])
    def test_unknown_or_backward_clocks_count_as_no_sleep(self, env: dict[str, str]) -> None:
        assert turn_budget.slept_seconds(env) == 0.0


class TestLongTranscript:
    """The caps hold once the request's tool output outgrows the tail the hooks read."""

    def _outgrown(self, tmp_path: Path, age: float) -> _Turn:
        turn = _Turn(tmp_path, age=age)
        line = "x" * (hookkit.TAIL_BYTES // 4)
        for _ in range(6):
            turn.agent()
            turn.records[-1]["message"]["content"][0]["content"] = line
        return turn

    def test_the_elapsed_cap_still_denies(self, tmp_path: Path) -> None:
        result = self._outgrown(tmp_path, age=CAPS.elapsed_sec + 1).check()
        assert result is not None
        assert result.match == "경과 시간"

    def test_a_request_within_the_caps_passes(self, tmp_path: Path) -> None:
        assert self._outgrown(tmp_path, age=BEFORE_CLOSING).check() is None


class TestClosingSlice:
    """A worker started just before the time cap returns after it."""

    def test_a_new_worker_is_denied_with_the_seconds_left(self, tmp_path: Path) -> None:
        result = _Turn(tmp_path, age=CAPS.elapsed_sec - 35).check()
        assert result is not None
        assert result.rule_id == "agent_closing"
        assert result.deny.startswith(agent_cap.MARKER)
        assert "35초" in result.deny and "[[CONTINUE]]" in result.deny

    def test_a_worker_before_the_slice_passes(self, tmp_path: Path) -> None:
        assert _Turn(tmp_path, age=BEFORE_CLOSING).check() is None

    def test_a_background_worker_passes(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, age=CAPS.elapsed_sec - 35)
        assert turn.check(tool_input={"subagent_type": "analyst", "run_in_background": True}) is None

    def test_a_workers_own_call_passes(self, tmp_path: Path) -> None:
        assert _Turn(tmp_path, age=CAPS.elapsed_sec - 35).check(agent_id="a1") is None


class TestCallCap:
    def test_a_call_past_the_cap_is_denied(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        for _ in range(CAPS.calls):
            turn.agent()
        result = turn.check()
        assert result is not None
        assert result.rule_id == "agent_cap"
        assert result.deny.startswith(agent_cap.MARKER)
        assert "받은 결과로 마무리" in result.deny
        assert "Grep" not in result.deny

    def test_the_last_call_under_the_cap_passes(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        for _ in range(CAPS.calls - 1):
            turn.agent()
        assert turn.check() is None

    def test_calls_of_this_guard_that_were_denied_do_not_count(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        for _ in range(CAPS.calls - 1):
            turn.agent()
        turn.agent(denied=True)
        turn.agent(denied=True)
        assert turn.check() is None

    def test_totals_survive_stop_hook_feedback(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        for _ in range(CAPS.calls - 1):
            turn.agent()
        turn.stop_feedback()
        turn.agent()
        assert turn.check() is not None

    def test_a_new_human_message_resets_the_count(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        for _ in range(CAPS.calls):
            turn.agent()
        turn.records.append({"type": "user", "message": {"role": "user", "content": "다음 요청"}})
        assert turn.check() is None


class TestOtherCaps:
    def test_elapsed_over_the_cap_denies(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, age=CAPS.elapsed_sec + 1)
        result = turn.check()
        assert result is not None
        assert "경과 시간" in result.deny

    def test_elapsed_under_the_cap_passes(self, tmp_path: Path) -> None:
        assert _Turn(tmp_path, age=BEFORE_CLOSING).check() is None

    def test_main_tokens_over_the_cap_deny(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        turn.main_usage(CAPS.main_tokens + 1)
        result = turn.check()
        assert result is not None
        assert "메인 토큰" in result.deny

    def test_a_streamed_message_counts_once(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        for _ in range(3):
            turn.records.append({"type": "assistant", "message": {
                "id": "same", "usage": {"input_tokens": CAPS.main_tokens // 2},
            }})
        assert turn.check() is None

    def test_sub_tokens_over_the_cap_deny(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        turn.agent(sub_tokens=CAPS.sub_tokens + 1)
        result = turn.check()
        assert result is not None
        assert "작업자 토큰" in result.deny

    def test_cache_reads_do_not_count_toward_main_tokens(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        turn.records.append({"type": "assistant", "message": {"id": "u1", "usage": {
            "input_tokens": 10, "cache_creation_input_tokens": 36_000,
            "output_tokens": 9_000, "cache_read_input_tokens": 546_000,
        }, "content": [{"type": "text", "text": "x"}]}})
        assert turn.check() is None

    def test_sub_tokens_prefer_usage_over_the_total_with_cache_reads(self) -> None:
        window = [{"toolUseResult": {"agentId": "a1", "totalTokens": 591_010, "usage": {
            "input_tokens": 10, "cache_creation_input_tokens": 36_000,
            "output_tokens": 9_000, "cache_read_input_tokens": 546_000,
        }}}]
        assert agent_cap.sub_tokens(window) == 45_010


class TestFinishReserve:
    def _reserve_start(self, cap: int) -> int:
        return cap - agent_cap.finish_reserve(cap)

    def test_below_the_reserve_threshold_passes(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        turn.main_usage(self._reserve_start(CAPS.main_tokens))
        assert turn.check() is None

    def test_main_tokens_inside_the_reserve_deny_with_a_finish_instruction(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        turn.main_usage(self._reserve_start(CAPS.main_tokens) + 1)
        result = turn.check()
        assert result is not None
        assert "최종 답을 바로 쓴다" in result.deny
        assert "[[CONTINUE]]" not in result.deny

    def test_sub_tokens_inside_the_reserve_deny_with_a_finish_instruction(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        turn.agent(sub_tokens=self._reserve_start(CAPS.sub_tokens) + 1)
        result = turn.check()
        assert result is not None
        assert "최종 답을 바로 쓴다" in result.deny

    def test_over_the_hard_cap_keeps_the_hard_reason(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        turn.main_usage(CAPS.main_tokens + 1)
        result = turn.check()
        assert result is not None
        assert "[[CONTINUE]]" in result.deny

    def test_the_final_answer_path_is_not_blocked(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        turn.main_usage(CAPS.main_tokens + 1)
        assert turn.check(tool_name="Read") is None


class TestRepeatedCall:
    def _over(self, tmp_path: Path, tokens: int) -> _Turn:
        turn = _Turn(tmp_path)
        turn.main_usage(tokens)
        return turn

    def test_a_call_after_a_hard_cap_denial_says_the_cap_is_reached(self, tmp_path: Path) -> None:
        turn = self._over(tmp_path, CAPS.main_tokens + 1)
        turn.agent(denied=True)
        result = turn.check()
        assert result is not None
        assert "이미 찼고" in result.deny and "다시 호출하지 말고" in result.deny
        assert "직접 조회" not in result.deny and "[[CONTINUE]]" not in result.deny

    def test_a_call_after_a_reserve_denial_says_the_cap_is_reached(self, tmp_path: Path) -> None:
        turn = self._over(tmp_path, CAPS.main_tokens - agent_cap.finish_reserve(CAPS.main_tokens) + 1)
        turn.agent(denied=True)
        result = turn.check()
        assert result is not None
        assert "이미 찼고" in result.deny

    def test_the_first_denial_keeps_its_reason(self, tmp_path: Path) -> None:
        result = self._over(tmp_path, CAPS.main_tokens + 1).check()
        assert result is not None
        assert "이미 찼고" not in result.deny and "[[CONTINUE]]" in result.deny

    def test_a_denial_before_the_last_human_input_is_not_a_repeat(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        turn.agent(denied=True)
        turn.records.append({"type": "user", "message": {"role": "user", "content": "다시 해줘"}})
        turn.main_usage(CAPS.main_tokens + 1)
        result = turn.check()
        assert result is not None
        assert "이미 찼고" not in result.deny


class TestScope:
    def test_a_worker_call_is_untouched(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        for _ in range(CAPS.calls):
            turn.agent()
        assert turn.check(agent_id="w1") is None

    def test_other_tools_are_untouched(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, age=CAPS.elapsed_sec + 1)
        assert turn.check(tool_name="Read") is None


class TestRoutes:
    def _fast(self, tmp_path: Path, age: float = 0.0) -> _Turn:
        turn = _Turn(tmp_path, age)
        turn.records[0]["message"]["content"] = "AutoRAG 가 뭐야? 어떻게 활용해?"
        return turn

    def test_a_concept_question_gets_the_fast_caps(self, tmp_path: Path) -> None:
        turn = self._fast(tmp_path)
        turn.agent()
        assert turn.check() is None
        turn.agent()
        result = turn.check()
        assert result is not None
        assert "상한 2회" in result.deny

    def test_a_concept_question_over_forty_five_seconds_is_denied(self, tmp_path: Path) -> None:
        turn = self._fast(tmp_path, age=50)
        result = turn.check()
        assert result is not None
        assert "경과 시간" in result.deny

    def test_a_work_request_gets_the_deep_caps(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        turn.records[0] = {"type": "user", "message": {"role": "user", "content": "AutoRAG 가 뭐야? 스레드 조사해줘"}}
        for _ in range(7):
            turn.agent()
        assert turn.check() is None
        turn.agent()
        result = turn.check()
        assert result is not None
        assert "상한 8회" in result.deny

    def test_deep_tokens_are_capped(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path)
        turn.agent(sub_tokens=agent_cap.DEEP_CAPS.sub_tokens + 1)
        result = turn.check()
        assert result is not None
        assert "작업자 토큰" in result.deny


class TestDispatch:
    def test_it_is_registered_for_every_tool(self) -> None:
        by_name = {name: bash_only for name, _, bash_only in dispatch.ORDER}
        assert by_name["agent_cap"] is False

    def test_turn_budget_runs_for_agent_calls(self) -> None:
        by_name = {name: bash_only for name, _, bash_only in dispatch.ORDER}
        assert by_name["turn_budget"] is False

    def test_a_late_agent_call_is_denied_through_the_dispatcher(self) -> None:
        env = {"TURN_DEADLINE_MONO": str(MONO + 100), "TURN_WRAPUP_SEC": "60"}
        call = hookkit.Call({"tool_name": "Agent", "session_id": "s1", "tool_input": {"subagent_type": "analyst"}}, env)
        reply = hookkit.run_guards(dispatch.guards(), call)
        assert reply is not None
        out = reply["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny"
        assert "[가드: turn_budget]" in out["permissionDecisionReason"]
