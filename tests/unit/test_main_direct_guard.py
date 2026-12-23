from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import agent_cap, agent_schema_guard, brief_guard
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

    def test_off_in_the_verifier_session(self) -> None:
        assert _verdict("Bash", env={**DELEGATING, "SCA_VERIFY_NESTED": "1"}) is None

    def test_does_not_depend_on_plan_gate(self) -> None:
        assert _verdict("Bash", env={**DELEGATING, "PLAN_GATE": "0"}) is not None


def test_plan_gate_handoff_name_matches_the_default_worker() -> None:
    from slack_cli_agent.config.agent_definition import HANDOFF_NAME
    from slack_cli_agent.guard.pretool import plan_gate

    assert plan_gate.HANDOFF_NAME == HANDOFF_NAME


class TestAgentCapReached:
    def _capped(self, tmp_path: Path, tokens: int, tool: str = "Grep") -> hookkit.GuardResult | None:
        path = tmp_path / "s.jsonl"
        rows = [
            {"type": "user", "message": {"role": "user", "content": "찾아줘"}},
            {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": tokens}, "content": []}},
        ]
        path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        data = {"tool_name": tool, "tool_input": {"pattern": "x"}, "transcript_path": str(path), "tool_use_id": "g1"}
        return guard.check(hookkit.Call(data, DELEGATING))

    def test_over_the_hard_cap_it_says_finish_from_the_evidence(self, tmp_path: Path) -> None:
        result = self._capped(tmp_path, agent_cap.DEEP_CAPS.main_tokens + 1)
        assert result is not None and result.rule_id == "main_direct"
        assert result.deny.startswith(guard.MARKER)
        assert "근거만으로 최종 답" in result.deny and "[[CONTINUE]]" in result.deny
        assert "맞는 작업자에게" not in result.deny and "handoff" not in result.deny

    def test_inside_the_reserve_it_says_finish_without_the_continue_line(self, tmp_path: Path) -> None:
        tokens = agent_cap.DEEP_CAPS.main_tokens - agent_cap.finish_reserve(agent_cap.DEEP_CAPS.main_tokens) + 1
        result = self._capped(tmp_path, tokens)
        assert result is not None
        assert "근거만으로 최종 답" in result.deny and "[[CONTINUE]]" not in result.deny

    def test_under_the_cap_the_delegate_reason_stays(self, tmp_path: Path) -> None:
        result = self._capped(tmp_path, 1000)
        assert result is not None
        assert "맞는 작업자에게" in result.deny and "근거만으로" not in result.deny

    def test_without_a_transcript_the_delegate_reason_stays(self) -> None:
        result = _verdict("Grep")
        assert result is not None and "맞는 작업자에게" in result.deny


class TestImageReadNamesTheDelegation:
    PATH = "/state/attachments/1700000000.000100/iOS_이미지.jpg"

    def _deny(self, path: str, env: dict[str, str] | None = None, tool: str = "Read") -> str:
        data = {"tool_name": tool, "tool_input": {"file_path": path}}
        result = guard.check(hookkit.Call(data, env or DELEGATING))
        assert result is not None
        return result.deny

    def test_the_brief_lines_in_the_reason_pass_the_brief_guards(self) -> None:
        deny = self._deny(self.PATH)
        assert "lookup" in deny and f"target: {self.PATH}" in deny
        brief = deny[deny.index("target: "):]
        call: dict[str, object] = {"subagent_type": "lookup", "prompt": brief}
        assert agent_schema_guard.missing_fields(call) == []
        assert brief_guard.missing_parts(brief) == []

    @pytest.mark.parametrize("path", ["/repo/a.py", "/repo/notes.md"])
    def test_other_files_get_no_image_brief(self, path: str) -> None:
        assert "target: " not in self._deny(path)

    def test_no_image_brief_without_the_lookup_worker(self) -> None:
        assert "target: " not in self._deny(self.PATH, env={"AGENT_DELEGATION": "handoff"})
