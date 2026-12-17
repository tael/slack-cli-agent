"""PreToolUse turn_budget: a Bash call whose timeout outlives the turn is denied."""

from __future__ import annotations

import time

from hook_support import run_hook

from slack_cli_agent.guard.pretool import turn_budget


class TestTurnBudget:
    def test_a_long_timeout_is_rejected_near_the_deadline(self) -> None:
        mono_deadline = time.monotonic() + 30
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

    def test_if_the_remaining_time_is_at_or_above_the_floor_it_shortens_timeout_and_passes(self) -> None:
        mono_deadline = time.monotonic() + 160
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

    def test_unspecified_timeout_default_is_also_reduced_to_the_remaining_time(self) -> None:
        mono_deadline = time.monotonic() + 100
        payload = {"tool_name": "Bash", "session_id": "s1", "tool_input": {"command": "ls"}}
        result, _ = run_hook(
            turn_budget.HOOK_SCRIPT, payload, {"TURN_DEADLINE_MONO": str(mono_deadline)}
        )
        assert result is not None
        assert 30_000 <= result["hookSpecificOutput"]["updatedInput"]["timeout"] <= 40_000

    def test_unspecified_timeout_uses_the_default_the_engine_exported(self) -> None:
        mono_deadline = time.monotonic() + 400
        payload = {"tool_name": "Bash", "session_id": "s1", "tool_input": {"command": "ls"}}
        env = {"TURN_DEADLINE_MONO": str(mono_deadline), "BASH_DEFAULT_TIMEOUT_MS": "600000"}
        result, _ = run_hook(turn_budget.HOOK_SCRIPT, payload, env)
        assert result is not None
        assert 330_000 <= result["hookSpecificOutput"]["updatedInput"]["timeout"] <= 340_000

    def test_default_that_fits_the_remaining_time_passes_through(self) -> None:
        mono_deadline = time.monotonic() + 800
        payload = {"tool_name": "Bash", "session_id": "s1", "tool_input": {"command": "ls"}}
        env = {"TURN_DEADLINE_MONO": str(mono_deadline), "BASH_DEFAULT_TIMEOUT_MS": "600000"}
        result, _ = run_hook(turn_budget.HOOK_SCRIPT, payload, env)
        assert result is None

    def test_rejects_if_the_remaining_time_is_below_the_floor(self) -> None:
        mono_deadline = time.monotonic() + 80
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

    def test_a_timeout_within_the_remaining_time_passes_through_unchanged(self) -> None:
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

    def test_run_in_background_passes_even_when_the_deadline_is_near(self) -> None:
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

    def test_without_deadline_env_human_session_so_passes(self) -> None:
        payload = {
            "tool_name": "Bash",
            "session_id": "s1",
            "tool_input": {"command": "sleep 900", "timeout": 900_000},
        }
        result, proc = run_hook(turn_budget.HOOK_SCRIPT, payload)
        assert proc.returncode == 0
        assert result is None

    def test_passes_when_time_is_sufficient(self) -> None:
        mono_deadline = time.monotonic() + 10_000
        payload = {
            "tool_name": "Bash",
            "session_id": "s1",
            "tool_input": {"command": "ls"},
        }
        result, proc = run_hook(
            turn_budget.HOOK_SCRIPT, payload, {"TURN_DEADLINE_MONO": str(mono_deadline)}
        )
        assert proc.returncode == 0
        assert result is None


class TestContinueTagHint:
    @staticmethod
    def _reply(remaining: float) -> dict:
        payload = {
            "tool_name": "Bash", "session_id": "s1", "tool_input": {"command": "sleep 100", "timeout": 600_000},
        }
        result, _ = run_hook(
            turn_budget.HOOK_SCRIPT, payload, {"TURN_DEADLINE_MONO": str(time.monotonic() + remaining)}
        )
        assert result is not None
        return result["hookSpecificOutput"]

    def test_the_deny_text_names_the_continue_tag(self) -> None:
        assert "[[CONTINUE]]" in self._reply(30)["permissionDecisionReason"]

    def test_the_clamp_text_names_the_continue_tag(self) -> None:
        assert "[[CONTINUE]]" in self._reply(160)["additionalContext"]
