"""PostToolUse output cap: save the full result, show the head and a re-read hint."""

from __future__ import annotations

import json
from pathlib import Path

from slack_cli_agent.engine.guard_hooks import guard_hook_settings
from slack_cli_agent.guard.posttool import output_cap

BIG = "가" * (output_cap.MAX_CHARS + 1)
ENV_KEY = output_cap.STATE_DIR_ENV


def _handle(tmp_path: Path, tool: str, response: object, session: str = "s1") -> dict[str, object] | None:
    data = {"tool_name": tool, "tool_response": response, "session_id": session}
    return output_cap.handle(data, {ENV_KEY: str(tmp_path)})


def _out(reply: dict[str, object] | None) -> dict[str, object]:
    assert reply is not None
    out = reply["hookSpecificOutput"]
    assert isinstance(out, dict)
    return out


class TestCap:
    def test_a_result_at_the_limit_is_left_alone(self, tmp_path: Path) -> None:
        assert _handle(tmp_path, "Bash", {"stdout": "x" * output_cap.MAX_CHARS}) is None
        assert not (tmp_path / output_cap.OUTPUT_DIR_NAME).exists()

    def test_a_bash_result_over_the_limit_is_saved_whole_and_replaced_by_head_and_hint(
        self, tmp_path: Path,
    ) -> None:
        out = _out(_handle(tmp_path, "Bash", {"stdout": BIG, "stderr": ""}))
        saved = tmp_path / output_cap.OUTPUT_DIR_NAME / "s1-1.txt"
        assert saved.read_text(encoding="utf-8") == BIG
        shown = out["updatedToolOutput"]
        assert isinstance(shown, dict)
        text = shown["stdout"]
        assert text.startswith("가" * output_cap.HEAD_CHARS)
        assert len(text) < output_cap.MAX_CHARS
        assert f"전문 저장 경로 : {saved}, Read offset/limit 로 다시 읽기" in text

    def test_a_string_and_an_mcp_text_block_are_replaced_too(self, tmp_path: Path) -> None:
        plain = _out(_handle(tmp_path, "WebFetch", BIG))["updatedToolOutput"]
        assert isinstance(plain, str)
        assert "전문 저장 경로" in plain
        mcp = _out(_handle(tmp_path, "mcp__x__list", {"content": [{"type": "text", "text": BIG}]}))
        replaced = mcp["updatedToolOutput"]
        assert isinstance(replaced, dict)
        blocks = replaced["content"]
        assert len(blocks) == 1
        assert "전문 저장 경로" in blocks[0]["text"]

    def test_a_shape_that_cannot_be_swapped_only_gets_the_path_as_additional_context(
        self, tmp_path: Path,
    ) -> None:
        out = _out(_handle(tmp_path, "Grep", {"matches": [BIG]}))
        assert "updatedToolOutput" not in out
        assert "전문 저장 경로" in str(out["additionalContext"])
        assert len(list((tmp_path / output_cap.OUTPUT_DIR_NAME).glob("*.txt"))) == 1

    def test_sequence_numbers_count_up_within_a_session(self, tmp_path: Path) -> None:
        _handle(tmp_path, "Bash", {"stdout": BIG})
        _handle(tmp_path, "Bash", {"stdout": BIG})
        names = sorted(p.name for p in (tmp_path / output_cap.OUTPUT_DIR_NAME).iterdir())
        assert names == ["s1-1.txt", "s1-2.txt"]

    def test_a_new_output_never_overwrites_an_earlier_saved_one(self, tmp_path: Path) -> None:
        directory = tmp_path / output_cap.OUTPUT_DIR_NAME
        directory.mkdir()
        earlier = directory / "s1-2.txt"
        earlier.write_text("earlier output", encoding="utf-8")
        shown = _out(_handle(tmp_path, "Bash", {"stdout": BIG}))["updatedToolOutput"]
        assert isinstance(shown, dict)
        saved = next(p for p in directory.iterdir() if p != earlier)
        assert earlier.read_text(encoding="utf-8") == "earlier output"
        assert saved.read_text(encoding="utf-8") == BIG
        assert output_cap.notice(saved) in str(shown["stdout"])

    def test_read_and_agent_results_are_exempt(self, tmp_path: Path) -> None:
        for tool in ("Read", "Agent", "Task"):
            assert _handle(tmp_path, tool, BIG) is None

    def test_a_bad_payload_never_raises(self, tmp_path: Path) -> None:
        assert output_cap.handle({"tool_name": "Bash", "tool_response": None}, {ENV_KEY: str(tmp_path)}) is None


def test_the_hook_is_registered_for_every_tool() -> None:
    hooks = guard_hook_settings()["hooks"]["PostToolUse"][0]["hooks"]
    assert any(str(output_cap.HOOK_SCRIPT) in h["command"] for h in hooks)
    json.dumps(hooks)
