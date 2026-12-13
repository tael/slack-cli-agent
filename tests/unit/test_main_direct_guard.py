from __future__ import annotations

from typing import Any

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import main_direct_guard as guard

DELEGATING = {"AGENT_DELEGATION": "lookup,analyst,handoff"}


def _verdict(tool: str, env: dict[str, str] | None = None, **extra: Any) -> hookkit.GuardResult | None:
    data = {"tool_name": tool, "tool_input": {"command": "date"}, **extra}
    return guard.check(hookkit.Call(data, DELEGATING if env is None else env))


class TestMainCallsOnlyAgents:
    @pytest.mark.parametrize("tool", ["Bash", "Read", "Grep", "WebFetch", "WebSearch", "Skill", "ToolSearch",
                                      "mcp__jira__jira_search", "Write"])
    def test_denies_any_non_agent_tool_from_the_main(self, tool: str) -> None:
        result = _verdict(tool)
        assert result is not None and result.deny.startswith(guard.MARKER)

    def test_reason_names_the_registered_workers_and_handoff_fallback(self) -> None:
        result = _verdict("Bash")
        assert result is not None
        assert "lookup, analyst, handoff" in result.deny and "없으면 handoff" in result.deny

    @pytest.mark.parametrize("tool", ["Agent", "Task"])
    def test_lets_agent_calls_through(self, tool: str) -> None:
        assert _verdict(tool) is None

    def test_lets_a_workers_own_calls_through(self) -> None:
        assert _verdict("Bash", agent_id="a1") is None

    def test_off_when_the_turn_cannot_delegate(self) -> None:
        assert _verdict("Bash", env={}) is None
        assert _verdict("Bash", env={"AGENT_DELEGATION": "0"}) is None

    @pytest.mark.parametrize("nested", ["SCA_PLAN_NESTED", "SCA_VERIFY_NESTED"])
    def test_off_in_nested_planner_and_verifier_sessions(self, nested: str) -> None:
        assert _verdict("Bash", env={**DELEGATING, nested: "1"}) is None

    def test_does_not_depend_on_plan_gate(self) -> None:
        assert _verdict("Bash", env={**DELEGATING, "PLAN_GATE": "0"}) is not None


def test_plan_gate_handoff_name_matches_the_default_worker() -> None:
    from slack_cli_agent.config.default_agents import HANDOFF_NAME
    from slack_cli_agent.guard.pretool import plan_gate

    assert plan_gate.HANDOFF_NAME == HANDOFF_NAME
