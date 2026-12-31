from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import agent_cap, agent_schema_guard, brief_guard
from slack_cli_agent.guard.pretool import main_direct_guard as guard
from slack_cli_agent.reliability.watchresult import background_command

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


class TestAWriteBegunBeforeTheTimeCap:
    CAP = agent_cap.DEEP_CAPS.elapsed_sec

    def _check(self, tmp_path: Path, tool: str, began_at: float, *, tools: str = "Bash,Write,Edit",
               later_result_at: float | None = None, command: str = "") -> hookkit.GuardResult | None:
        now = datetime.now(UTC)
        start = now - timedelta(seconds=self.CAP + 5)

        def at(sec: float) -> str:
            return (start + timedelta(seconds=sec)).isoformat()

        def result(use_id: str, sec: float) -> dict[str, Any]:
            block = {"type": "tool_result", "tool_use_id": use_id, "content": "ok"}
            return {"type": "user", "timestamp": at(sec), "message": {"role": "user", "content": [block]}}

        call = {"type": "tool_use", "id": "w1", "name": tool, "input": {}}
        rows = [
            {"type": "user", "timestamp": at(0), "message": {"role": "user", "content": "고쳐줘"}},
            result("t0", began_at),
            {"type": "assistant", "timestamp": at(self.CAP + 4), "message": {"id": "m1", "content": [call]}},
        ]
        if later_result_at is not None:
            rows.append(result("t9", later_result_at))
        path = tmp_path / "s.jsonl"
        path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        data = {"tool_name": tool, "tool_input": {"command": command},
                "transcript_path": str(path), "tool_use_id": "w1"}
        return guard.check(hookkit.Call(data, {**DELEGATING, "SCA_MAIN_DIRECT": tools}))

    @pytest.mark.parametrize("tool", ["Write", "Edit"])
    def test_a_file_write_begun_in_time_is_saved(self, tmp_path: Path, tool: str) -> None:
        assert self._check(tmp_path, tool, self.CAP - 60) is None

    def test_a_result_after_the_call_does_not_move_its_beginning(self, tmp_path: Path) -> None:
        assert self._check(tmp_path, "Write", self.CAP - 60, later_result_at=self.CAP + 4) is None

    def test_a_write_begun_past_the_cap_is_denied(self, tmp_path: Path) -> None:
        assert self._check(tmp_path, "Write", self.CAP + 1) is not None

    def test_a_command_begun_in_time_is_still_denied(self, tmp_path: Path) -> None:
        assert self._check(tmp_path, "Bash", self.CAP - 60, command="uv run pytest -q") is not None

    @pytest.mark.parametrize("tail", ["", "sleep 5; cat /s/watch-out/r1.out"])
    def test_a_background_launch_begun_in_time_still_starts(self, tmp_path: Path, tail: str) -> None:
        command = background_command("scripts/check", "r1", "/s/watch-out") + tail
        assert self._check(tmp_path, "Bash", self.CAP - 60, command=command) is None

    def test_a_background_launch_begun_past_the_cap_is_denied(self, tmp_path: Path) -> None:
        command = background_command("scripts/check", "r1", "/s/watch-out")
        assert self._check(tmp_path, "Bash", self.CAP + 1, command=command) is not None

    def test_a_tool_the_turn_does_not_hold_is_still_denied(self, tmp_path: Path) -> None:
        assert self._check(tmp_path, "Write", self.CAP - 60, tools="Bash") is not None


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
