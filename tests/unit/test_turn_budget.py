"""PreToolUse turn_budget: a Bash call whose timeout outlives the turn is denied."""

from __future__ import annotations

import time

from hook_support import run_hook

from slack_cli_agent.guard.pretool import turn_budget

#: The engine pins background tasks off; tests of the plain deny say so.
BG_OFF = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}
BG_ON = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": ""}


class TestTurnBudget:
    def test_a_long_timeout_is_rejected_near_the_deadline(self) -> None:
        mono_deadline = time.monotonic() + 30
        payload = {
            "tool_name": "Bash",
            "session_id": "s1",
            "tool_input": {"command": "sleep 100", "timeout": 90_000},
        }
        result, proc = run_hook(
            turn_budget.HOOK_SCRIPT, payload, {**BG_OFF, "TURN_DEADLINE_MONO": str(mono_deadline)}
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
            turn_budget.HOOK_SCRIPT, payload, {**BG_OFF, "TURN_DEADLINE_MONO": str(mono_deadline)}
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
            turn_budget.HOOK_SCRIPT, payload,
            {**BG_OFF, "TURN_DEADLINE_MONO": str(time.monotonic() + remaining)},
        )
        assert result is not None
        return result["hookSpecificOutput"]

    def test_the_deny_text_names_the_continue_tag(self) -> None:
        assert "[[CONTINUE]]" in self._reply(30)["permissionDecisionReason"]

    def test_the_clamp_text_names_the_continue_tag(self) -> None:
        assert "[[CONTINUE]]" in self._reply(160)["additionalContext"]


def _run(tool: str, tool_input: dict, remaining: float, extra: dict | None = None, env: dict | None = None):
    payload = {"tool_name": tool, "session_id": "s1", "tool_input": tool_input, **(extra or {})}
    result, proc = run_hook(
        turn_budget.HOOK_SCRIPT, payload,
        {"TURN_DEADLINE_MONO": str(time.monotonic() + remaining), **(env or {})},
    )
    assert proc.returncode == 0
    return result


class TestAgentBlock:
    # remaining = deadline - 60s wrap-up, so 179 / 181 straddle the 120s floor.
    def test_agent_is_denied_below_120_seconds(self) -> None:
        result = _run("Agent", {"prompt": "x"}, 179)
        out = result["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny"
        assert "[[CONTINUE]]" in out["permissionDecisionReason"]
        assert "[[WATCH]]" in out["permissionDecisionReason"]

    def test_agent_passes_at_120_seconds_or_more(self) -> None:
        assert _run("Agent", {"prompt": "x"}, 185) is None

    def test_background_agent_passes_when_background_works(self) -> None:
        assert _run("Agent", {"prompt": "x", "run_in_background": True}, 100, env=BG_ON) is None

    def test_background_agent_is_denied_when_background_is_disabled(self) -> None:
        result = _run("Agent", {"prompt": "x", "run_in_background": True}, 100, env=BG_OFF)
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_agent_without_deadline_passes(self) -> None:
        payload = {"tool_name": "Agent", "session_id": "s1", "tool_input": {"prompt": "x"}}
        result, _ = run_hook(turn_budget.HOOK_SCRIPT, payload)
        assert result is None


class TestBackgroundSwitch:
    # A 600s timeout never fits; remaining is deadline - 60s.
    def test_under_30_seconds_becomes_a_background_call(self) -> None:
        result = _run("Bash", {"command": "sleep 100", "timeout": 600_000}, 89, env=BG_ON)
        out = result["hookSpecificOutput"]
        assert "permissionDecision" not in out
        assert out["updatedInput"] == {"command": "sleep 100", "timeout": 600_000, "run_in_background": True}

    def test_30_seconds_or_more_still_clamps(self) -> None:
        out = _run("Bash", {"command": "sleep 100", "timeout": 600_000}, 91, env=BG_ON)["hookSpecificOutput"]
        assert "run_in_background" not in out["updatedInput"]
        assert out["updatedInput"]["timeout"] >= 29_000

    def test_the_deny_stays_when_background_tasks_are_disabled(self) -> None:
        out = _run("Bash", {"command": "sleep 100", "timeout": 600_000}, 89, env=BG_OFF)["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny"


class TestOvershootGrace:
    # _run(remaining) is the deadline distance; usable time is remaining - 60.
    def test_an_overshoot_just_inside_the_grace_is_not_rewritten(self) -> None:
        assert _run("Bash", {"command": "ls", "timeout": 129_000}, 160, env=BG_OFF) is None

    def test_an_overshoot_just_past_the_grace_is_clamped(self) -> None:
        out = _run("Bash", {"command": "ls", "timeout": 131_000}, 160, env=BG_OFF)["hookSpecificOutput"]
        assert 99_000 <= out["updatedInput"]["timeout"] <= 100_000

    def test_the_default_timeout_overshoot_is_judged_the_same_way(self) -> None:
        env = {**BG_OFF, "BASH_DEFAULT_TIMEOUT_MS": "150000"}
        assert _run("Bash", {"command": "ls"}, 185, env=env) is None
        assert _run("Bash", {"command": "ls"}, 150, env=env) is not None


class TestWorkerMargin:
    # Worker margin is 120s, main is 60s: 140s left clamps for main (80s) but denies a worker (20s).
    def test_main_call_at_140_seconds_is_clamped_not_denied(self) -> None:
        out = _run("Bash", {"command": "ls", "timeout": 300_000}, 140, env=BG_OFF)["hookSpecificOutput"]
        assert "permissionDecision" not in out
        assert 75_000 <= out["updatedInput"]["timeout"] <= 80_000

    def test_worker_call_at_140_seconds_is_denied(self) -> None:
        extra = {"agent_id": "a1", "agent_type": "coder"}
        out = _run("Bash", {"command": "ls", "timeout": 300_000}, 140, extra, BG_OFF)["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny"

    def test_worker_call_with_only_agent_type_counts_as_worker(self) -> None:
        out = _run("Bash", {"command": "ls", "timeout": 300_000}, 140, {"agent_type": "coder"}, BG_OFF)
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_worker_call_that_fits_the_margin_passes(self) -> None:
        extra = {"agent_id": "a1"}
        assert _run("Bash", {"command": "ls", "timeout": 30_000}, 200, extra, BG_OFF) is None
