"""PreToolUse agent_cap: the main's Agent calls on a single-change turn are capped."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import agent_cap, dispatch

NOW = 1_000_000.0
MONO = 5_000.0


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(time, "monotonic", lambda: MONO)


def _plan(**extra: Any) -> dict[str, Any]:
    return {"status": "ok", "type": "lite", "started_at": NOW, "change": {"target": "channels.json"}, **extra}


class _Turn:
    """A transcript on disk plus the plan file next to it."""

    def __init__(self, tmp_path: Path, plan: dict[str, Any] | None) -> None:
        self.path = tmp_path / "s.jsonl"
        self.records: list[dict[str, Any]] = [
            {"type": "user", "message": {"role": "user", "content": "채널 설정 하나 바꿔줘"}},
        ]
        self._n = 0
        if plan is not None:
            Path(str(self.path) + ".plan.json").write_text(json.dumps(plan), encoding="utf-8")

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


class TestCallCap:
    def test_the_fourth_agent_call_is_denied(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        for _ in range(3):
            turn.agent()
        result = turn.check()
        assert result is not None
        assert result.rule_id == "agent_cap"
        assert result.deny.startswith(agent_cap.MARKER)
        assert "받은 결과로 마무리" in result.deny
        assert "Grep" not in result.deny

    def test_the_third_agent_call_passes(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        turn.agent()
        turn.agent()
        assert turn.check() is None

    def test_planner_calls_are_not_counted(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        turn.agent("planner")
        turn.agent()
        turn.agent()
        assert turn.check() is None

    def test_a_planner_call_itself_is_never_denied(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        for _ in range(3):
            turn.agent()
        assert turn.check("planner") is None

    def test_calls_of_this_guard_that_were_denied_do_not_count(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        turn.agent()
        turn.agent()
        turn.agent(denied=True)
        turn.agent(denied=True)
        assert turn.check() is None

    def test_totals_survive_stop_hook_feedback(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        turn.agent()
        turn.agent()
        turn.stop_feedback()
        turn.agent()
        assert turn.check() is not None

    def test_a_new_human_message_resets_the_count(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        for _ in range(3):
            turn.agent()
        turn.records.append({"type": "user", "message": {"role": "user", "content": "다음 요청"}})
        assert turn.check() is None


class TestOtherCaps:
    def test_elapsed_over_ninety_seconds_denies(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan(started_at=NOW - 120))
        result = turn.check()
        assert result is not None
        assert "경과 시간" in result.deny

    def test_elapsed_under_the_cap_passes(self, tmp_path: Path) -> None:
        assert _Turn(tmp_path, _plan(started_at=NOW - 30)).check() is None

    def test_a_settled_plan_without_started_at_measures_from_the_finish_minus_planner_time(
        self, tmp_path: Path,
    ) -> None:
        plan = _plan(finished_at=NOW - 80, elapsed_sec=15.0)
        del plan["started_at"]
        result = _Turn(tmp_path, plan).check()
        assert result is not None
        assert "경과 시간" in result.deny

    def test_a_settled_plan_inside_the_cap_passes(self, tmp_path: Path) -> None:
        plan = _plan(finished_at=NOW - 60, elapsed_sec=10.0)
        del plan["started_at"]
        assert _Turn(tmp_path, plan).check() is None

    def test_main_tokens_over_the_cap_deny(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        turn.main_usage(agent_cap.MAX_MAIN_TOKENS + 1)
        result = turn.check()
        assert result is not None
        assert "메인 토큰" in result.deny

    def test_a_streamed_message_counts_once(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        for _ in range(3):
            turn.records.append({"type": "assistant", "message": {"id": "same", "usage": {"input_tokens": 90_000}}})
        assert turn.check() is None

    def test_sub_tokens_over_the_cap_deny(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        turn.agent(sub_tokens=agent_cap.MAX_SUB_TOKENS + 1)
        result = turn.check()
        assert result is not None
        assert "작업자 토큰" in result.deny

    def test_cache_reads_do_not_count_toward_main_tokens(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, None)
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
        turn = _Turn(tmp_path, _plan())
        turn.main_usage(self._reserve_start(agent_cap.MAX_MAIN_TOKENS))
        assert turn.check() is None

    def test_main_tokens_inside_the_reserve_deny_with_a_finish_instruction(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        turn.main_usage(self._reserve_start(agent_cap.MAX_MAIN_TOKENS) + 1)
        result = turn.check()
        assert result is not None
        assert "최종 답을 바로 쓴다" in result.deny
        assert "[[CONTINUE]]" not in result.deny

    def test_sub_tokens_inside_the_reserve_deny_with_a_finish_instruction(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        turn.agent(sub_tokens=self._reserve_start(agent_cap.MAX_SUB_TOKENS) + 1)
        result = turn.check()
        assert result is not None
        assert "최종 답을 바로 쓴다" in result.deny

    def test_over_the_hard_cap_keeps_the_hard_reason(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        turn.main_usage(agent_cap.MAX_MAIN_TOKENS + 1)
        result = turn.check()
        assert result is not None
        assert "[[CONTINUE]]" in result.deny

    def test_the_final_answer_path_is_not_blocked(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        turn.main_usage(agent_cap.MAX_MAIN_TOKENS + 1)
        assert turn.check(tool_name="Read") is None


class TestRepeatedCall:
    def _over(self, tmp_path: Path, tokens: int) -> _Turn:
        turn = _Turn(tmp_path, _plan())
        turn.main_usage(tokens)
        return turn

    def test_a_call_after_a_hard_cap_denial_says_the_cap_is_reached(self, tmp_path: Path) -> None:
        turn = self._over(tmp_path, agent_cap.MAX_MAIN_TOKENS + 1)
        turn.agent(denied=True)
        result = turn.check()
        assert result is not None
        assert "이미 찼고" in result.deny and "다시 호출하지 말고" in result.deny
        assert "직접 조회" not in result.deny and "[[CONTINUE]]" not in result.deny

    def test_a_call_after_a_reserve_denial_says_the_cap_is_reached(self, tmp_path: Path) -> None:
        turn = self._over(tmp_path, agent_cap.MAX_MAIN_TOKENS - agent_cap.finish_reserve(agent_cap.MAX_MAIN_TOKENS) + 1)
        turn.agent(denied=True)
        result = turn.check()
        assert result is not None
        assert "이미 찼고" in result.deny

    def test_the_first_denial_keeps_its_reason(self, tmp_path: Path) -> None:
        result = self._over(tmp_path, agent_cap.MAX_MAIN_TOKENS + 1).check()
        assert result is not None
        assert "이미 찼고" not in result.deny and "[[CONTINUE]]" in result.deny

    def test_a_denial_before_the_last_human_input_is_not_a_repeat(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        turn.agent(denied=True)
        turn.records.append({"type": "user", "message": {"role": "user", "content": "다시 해줘"}})
        turn.main_usage(agent_cap.MAX_MAIN_TOKENS + 1)
        result = turn.check()
        assert result is not None
        assert "이미 찼고" not in result.deny


class TestScope:
    def test_a_plan_without_change_is_untouched(self, tmp_path: Path) -> None:
        plan = _plan()
        del plan["change"]
        turn = _Turn(tmp_path, plan)
        for _ in range(5):
            turn.agent()
        assert turn.check() is None

    def test_a_non_lite_plan_is_untouched(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan(type="branch"))
        for _ in range(5):
            turn.agent()
        assert turn.check() is None

    def test_a_promoted_lite_plan_is_untouched(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan(lite_promoted="도구"))
        for _ in range(5):
            turn.agent()
        assert turn.check() is None

    def test_no_plan_file_is_untouched(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, None)
        for _ in range(5):
            turn.agent()
        assert turn.check() is None

    def test_a_worker_call_is_untouched(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan())
        for _ in range(5):
            turn.agent()
        assert turn.check(agent_id="w1") is None

    def test_other_tools_are_untouched(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, _plan(started_at=NOW - 500))
        assert turn.check(tool_name="Read") is None


class TestRoutes:
    def _fast(self, tmp_path: Path, plan: dict[str, Any] | None = None) -> _Turn:
        turn = _Turn(tmp_path, plan)
        turn.records[0] = {"type": "user", "message": {"role": "user", "content": "AutoRAG 가 뭐야? 어떻게 활용해?"}}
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
        turn = self._fast(tmp_path, {"status": "ok", "type": "branch", "started_at": NOW - 50})
        result = turn.check()
        assert result is not None
        assert "경과 시간" in result.deny

    def test_elapsed_falls_back_to_the_human_message_timestamp(self, tmp_path: Path) -> None:
        turn = self._fast(tmp_path)
        turn.records[0]["timestamp"] = "1970-01-12T13:45:00+00:00"
        result = turn.check()
        assert result is not None
        assert "경과 시간" in result.deny

    def test_a_work_request_gets_the_deep_caps(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, None)
        turn.records[0] = {"type": "user", "message": {"role": "user", "content": "AutoRAG 가 뭐야? 스레드 조사해줘"}}
        for _ in range(7):
            turn.agent()
        assert turn.check() is None
        turn.agent()
        result = turn.check()
        assert result is not None
        assert "상한 8회" in result.deny

    def test_deep_tokens_are_capped(self, tmp_path: Path) -> None:
        turn = _Turn(tmp_path, None)
        turn.agent(sub_tokens=agent_cap.DEEP_CAPS.sub_tokens + 1)
        result = turn.check()
        assert result is not None
        assert "작업자 토큰" in result.deny

    def test_a_change_plan_keeps_the_change_caps(self, tmp_path: Path) -> None:
        turn = self._fast(tmp_path, _plan())
        turn.agent()
        turn.agent()
        assert turn.check() is None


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
