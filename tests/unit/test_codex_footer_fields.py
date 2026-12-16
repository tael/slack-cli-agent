from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from slack_cli_agent.engine.transcript import CodexTranscriptReader
from slack_cli_agent.observability.request_timing import RequestTimingCalculator

BASE = datetime(2026, 12, 16, 7, 47, 0, tzinfo=UTC).timestamp()


def _stamp(offset: float) -> str:
    return datetime.fromtimestamp(BASE + offset, tz=UTC).isoformat().replace("+00:00", "Z")


def _call(offset: float, call_id: str) -> dict:
    return {
        "timestamp": _stamp(offset), "type": "response_item",
        "payload": {"type": "custom_tool_call", "name": "exec", "call_id": call_id, "input": "ls"},
    }


def _output(offset: float, call_id: str) -> dict:
    return {
        "timestamp": _stamp(offset), "type": "response_item",
        "payload": {"type": "custom_tool_call_output", "call_id": call_id, "output": "ok"},
    }


def _context(offset: float, model: str) -> dict:
    return {"timestamp": _stamp(offset), "type": "turn_context", "payload": {"model": model, "effort": "medium"}}


def _write(home: Path, session_id: str, lines: list[dict]) -> None:
    path = home / ".codex" / "sessions" / "2026" / "12" / "16" / f"rollout-2026-12-16T07-47-00-{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


def _reader(home: Path) -> CodexTranscriptReader:
    return CodexTranscriptReader(workdir=Path("/w"), home=home)


def test_tool_usage_lists_exec_calls_since_turn_start(tmp_path: Path) -> None:
    _write(tmp_path, "s1", [_call(-100, "old"), _output(-99, "old"), _call(1, "a"), _output(2, "a"), _call(3, "b")])
    assert _reader(tmp_path).turn_tool_usage("s1", BASE) == (("exec", "exec"), ())


def test_tool_usage_none_for_missing_rollout(tmp_path: Path) -> None:
    assert _reader(tmp_path).turn_tool_usage("missing", BASE) is None


def test_turn_model_is_the_model_of_the_turn_context(tmp_path: Path) -> None:
    _write(tmp_path, "s2", [_context(-100, "older-model"), _context(1, "gpt-5.6-sol"), _call(2, "a")])
    assert _reader(tmp_path).turn_model("s2", BASE) == "gpt-5.6-sol"


def test_turn_model_none_without_context_in_turn(tmp_path: Path) -> None:
    _write(tmp_path, "s3", [_context(-100, "older-model"), _call(2, "a")])
    assert _reader(tmp_path).turn_model("s3", BASE) is None
    assert _reader(tmp_path).turn_model("missing", BASE) is None


def test_timing_events_carry_call_ids_and_one_message_id_per_response(tmp_path: Path) -> None:
    _write(tmp_path, "s4", [
        _call(1, "a"), _call(1.1, "b"), _output(2, "a"), _output(2.1, "b"), _call(3, "c"), _output(4, "c"),
    ])
    events = _reader(tmp_path).read_timing("s4", BASE)
    uses = [e for e in events if e.kind == "tool_use"]
    assert [e.tool_uses for e in uses] == [(("a", "exec"),), (("b", "exec"),), (("c", "exec"),)]
    assert uses[0].message_id == uses[1].message_id
    assert uses[1].message_id != uses[2].message_id
    assert [e.tool_results for e in events if e.kind == "tool_result"] == [("a",), ("b",), ("c",)]


def test_request_timing_counts_tool_calls_for_codex(tmp_path: Path) -> None:
    _write(tmp_path, "s5", [
        _call(1, "a"), _call(1.1, "b"), _output(2, "a"), _output(2.1, "b"), _call(3, "c"), _output(4, "c"),
    ])
    timing = RequestTimingCalculator(lambda engine: _reader(tmp_path)).compute(
        engine="codex", session_id="s5", start=BASE, engine_start=BASE, engine_end=BASE + 5,
    )
    assert (timing.tool_round_trips, timing.tool_calls) == (2, 3)
