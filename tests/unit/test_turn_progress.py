"""turn_progress: what a cut-off Claude turn had done, read from its session transcript."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from slack_cli_agent.engine.transcript import ClaudeTranscriptReader
from slack_cli_agent.engine.turn_progress import LAST_TEXT_MAX_CHARS, read_turn_progress

START = 1_700_000_000.0


def iso(offset: float) -> str:
    return datetime.fromtimestamp(START + offset, UTC).isoformat()


def line(offset: float, role: str, content: list[dict], **extra: object) -> dict:
    return {"timestamp": iso(offset), "type": role, "message": {"role": role, "content": content}, **extra}


def text(value: str) -> dict:
    return {"type": "text", "text": value}


def call(call_id: str, name: str) -> dict:
    return {"type": "tool_use", "id": call_id, "name": name, "input": {"command": "x"}}


def result(call_id: str, *, error: bool = False) -> dict:
    return {"type": "tool_result", "tool_use_id": call_id, "content": "ok", "is_error": error}


def reader_with(tmp_path: Path, lines: list[dict]) -> ClaudeTranscriptReader:
    reader = ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path)
    path = reader.transcript_path("s1")
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(item) + "\n" for item in lines), encoding="utf-8")
    return reader


def test_reads_the_last_text_and_the_answered_calls_of_this_turn(tmp_path: Path) -> None:
    reader = reader_with(tmp_path, [
        line(-50, "assistant", [text("이전 턴의 말")]),
        line(1, "assistant", [text("파일을 읽는 중"), call("a", "Read")]),
        line(2, "user", [result("a")]),
        line(3, "assistant", [call("b", "Bash"), call("c", "Read")]),
        line(4, "user", [result("b", error=True), result("c")]),
        line(5, "assistant", [call("d", "Bash")]),
        line(6, "assistant", [text("테스트를 돌리는 중")]),
    ])
    progress = read_turn_progress(reader, "s1", START)
    assert progress is not None
    assert progress.last_text == "테스트를 돌리는 중"
    assert dict(progress.tool_counts) == {"Read": 2, "Bash": 1}
    assert progress.tool_errors == 1


def test_a_subagent_line_is_not_the_turns_own_progress(tmp_path: Path) -> None:
    reader = reader_with(tmp_path, [
        line(1, "assistant", [text("본 스레드")]),
        line(2, "assistant", [text("서브에이전트")], isSidechain=True),
    ])
    progress = read_turn_progress(reader, "s1", START)
    assert progress is not None and progress.last_text == "본 스레드"


def test_a_long_last_text_is_cut(tmp_path: Path) -> None:
    reader = reader_with(tmp_path, [line(1, "assistant", [text("가" * 2000)])])
    progress = read_turn_progress(reader, "s1", START)
    assert progress is not None and len(progress.last_text) == LAST_TEXT_MAX_CHARS
    assert progress.last_text.endswith("가…")


def test_a_last_text_within_the_limit_has_no_mark(tmp_path: Path) -> None:
    reader = reader_with(tmp_path, [line(1, "assistant", [text("가" * LAST_TEXT_MAX_CHARS)])])
    progress = read_turn_progress(reader, "s1", START)
    assert progress is not None and progress.last_text == "가" * LAST_TEXT_MAX_CHARS


def test_nothing_readable_gives_none(tmp_path: Path) -> None:
    assert read_turn_progress(ClaudeTranscriptReader(workdir=Path("/w"), home=tmp_path), "s1", START) is None
    reader = reader_with(tmp_path, [line(-50, "assistant", [text("이전 턴")])])
    assert read_turn_progress(reader, "s1", START) is None
