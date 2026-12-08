"""PreToolUse turn_budget: a Bash call whose timeout outlives the turn is denied."""

from __future__ import annotations

import time

from hook_support import run_hook

from slack_cli_agent.guard.pretool import turn_budget


class TestTurnBudget:
    def test_마감_임박에_긴_timeout_은_거부한다(self) -> None:
        mono_deadline = time.monotonic() + 30  # 여유(60초)를 빼면 이미 마이너스
        payload = {
            "tool_name": "Bash",
            "session_id": "s1",
            "tool_input": {"command": "sleep 100", "timeout": 90_000},
        }
        result, proc = run_hook(
            turn_budget.HOOK_SCRIPT, payload, {"TURN_DEADLINE_MONO": str(mono_deadline)}
        )
        assert proc.returncode == 0
        assert result is not None
        hook_out = result["hookSpecificOutput"]
        assert hook_out["hookEventName"] == "PreToolUse"
        assert hook_out["permissionDecision"] == "deny"

    def test_남은_시간이_하한_이상이면_timeout_을_줄여_통과한다(self) -> None:
        mono_deadline = time.monotonic() + 160  # 여유 60초를 빼면 약 100초
        payload = {
            "tool_name": "Bash",
            "session_id": "s1",
            "tool_input": {"command": "sleep 100", "timeout": 600_000},
        }
        result, proc = run_hook(
            turn_budget.HOOK_SCRIPT, payload, {"TURN_DEADLINE_MONO": str(mono_deadline)}
        )
        assert proc.returncode == 0
        assert result is not None
        hook_out = result["hookSpecificOutput"]
        assert "permissionDecision" not in hook_out
        new_input = hook_out["updatedInput"]
        assert new_input["command"] == "sleep 100"
        assert 90_000 <= new_input["timeout"] <= 100_000
        assert "run_in_background" in hook_out["additionalContext"]

    def test_timeout_미지정_기본값도_남은_시간으로_줄인다(self) -> None:
        mono_deadline = time.monotonic() + 100  # 여유를 빼면 약 40초 < 기본 120초
        payload = {"tool_name": "Bash", "session_id": "s1", "tool_input": {"command": "ls"}}
        result, _ = run_hook(
            turn_budget.HOOK_SCRIPT, payload, {"TURN_DEADLINE_MONO": str(mono_deadline)}
        )
        assert result is not None
        assert 30_000 <= result["hookSpecificOutput"]["updatedInput"]["timeout"] <= 40_000

    def test_남은_시간이_하한_미만이면_거부한다(self) -> None:
        mono_deadline = time.monotonic() + 80  # 여유를 빼면 약 20초 < 하한 30초
        payload = {
            "tool_name": "Bash",
            "session_id": "s1",
            "tool_input": {"command": "sleep 100", "timeout": 90_000},
        }
        result, _ = run_hook(
            turn_budget.HOOK_SCRIPT, payload, {"TURN_DEADLINE_MONO": str(mono_deadline)}
        )
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_남은_시간_이내_timeout_은_그대로_통과한다(self) -> None:
        mono_deadline = time.monotonic() + 160
        payload = {
            "tool_name": "Bash",
            "session_id": "s1",
            "tool_input": {"command": "ls", "timeout": 30_000},
        }
        result, _ = run_hook(
            turn_budget.HOOK_SCRIPT, payload, {"TURN_DEADLINE_MONO": str(mono_deadline)}
        )
        assert result is None

    def test_run_in_background_은_마감이_임박해도_통과한다(self) -> None:
        mono_deadline = time.monotonic() + 5
        payload = {
            "tool_name": "Bash",
            "session_id": "s1",
            "tool_input": {"command": "sleep 100", "timeout": 90_000, "run_in_background": True},
        }
        result, proc = run_hook(
            turn_budget.HOOK_SCRIPT, payload, {"TURN_DEADLINE_MONO": str(mono_deadline)}
        )
        assert proc.returncode == 0
        assert result is None

    def test_deadline_env_이_없으면_사람_세션이라_통과한다(self) -> None:
        payload = {
            "tool_name": "Bash",
            "session_id": "s1",
            "tool_input": {"command": "sleep 900", "timeout": 900_000},
        }
        result, proc = run_hook(turn_budget.HOOK_SCRIPT, payload)
        assert proc.returncode == 0
        assert result is None

    def test_시간이_충분하면_통과한다(self) -> None:
        mono_deadline = time.monotonic() + 10_000
        payload = {
            "tool_name": "Bash",
            "session_id": "s1",
            # timeout 을 안 주면 기본 120초로 본다 - 그래도 10000초 마감엔 넉넉하다
            "tool_input": {"command": "ls"},
        }
        result, proc = run_hook(
            turn_budget.HOOK_SCRIPT, payload, {"TURN_DEADLINE_MONO": str(mono_deadline)}
        )
        assert proc.returncode == 0
        assert result is None
