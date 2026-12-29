"""JSONL is delimited by "\\n" only; a JSON string may hold other line breaks unescaped."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_engine import SETTINGS, codex_profile

from slack_cli_agent.core.jsonl import jsonl_lines
from slack_cli_agent.engine.claude_result import _last_result_line
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.transcript import ClaudeTranscriptReader

SEPARATORS = ["\u2028", "\u2029", "\u0085"]


def _jsonl(*rows: dict[str, object]) -> str:
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def test_splits_on_newline_only_and_drops_carriage_return() -> None:
    assert jsonl_lines("a\u2028b\r\nc\u0085d\n") == ["a\u2028b", "c\u0085d"]
    assert jsonl_lines("") == []
    assert jsonl_lines('{"a": 1}\n{"cut') == ['{"a": 1}', '{"cut']


@pytest.mark.parametrize("sep", SEPARATORS)
def test_codex_reads_an_answer_holding_a_separator(tmp_path: Path, sep: str) -> None:
    body = f"가{sep}나"
    stdout = _jsonl(
        {"type": "thread.started", "thread_id": "th"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": body}},
        {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
    )
    response = CodexEngine(codex_profile(tmp_path), SETTINGS).parse(stdout, "", 0)
    assert response.ok
    assert response.body == body


@pytest.mark.parametrize("sep", SEPARATORS)
def test_gemini_reads_an_answer_holding_a_separator(tmp_path: Path, sep: str) -> None:
    body = f"가{sep}나"
    stdout = _jsonl({"event": "result", "result": {"status": "SUCCESS", "response": body}})
    response = GeminiEngine(codex_profile(tmp_path), SETTINGS).parse(stdout, "", 0)
    assert response.ok
    assert response.body == body


@pytest.mark.parametrize("sep", SEPARATORS)
def test_claude_reads_a_result_line_holding_a_separator(sep: str) -> None:
    body = f"가{sep}나"
    event = _last_result_line(_jsonl({"type": "system"}, {"type": "result", "result": body}))
    assert event is not None
    assert event["result"] == body


@pytest.mark.parametrize("sep", SEPARATORS)
def test_transcript_keeps_a_row_holding_a_separator(tmp_path: Path, sep: str) -> None:
    reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
    path = reader.transcript_path("s1")
    path.parent.mkdir(parents=True)
    path.write_text(_jsonl({
        "timestamp": "2026-09-01T00:00:00Z",
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": f"가{sep}나"}]},
    }), encoding="utf-8")
    assert len(reader.read("s1")) == 1
    assert len(reader.read_timing("s1")) == 1
