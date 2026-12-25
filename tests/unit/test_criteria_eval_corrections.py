from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.core.auto_resume import CONTINUE_TEXT, TIMEOUT_TEXT, UNFINISHED_TEXT
from slack_cli_agent.core.context import AUTO_RESUME_KEY, WATCH_FOLLOWUP_KEY, RequestContext
from slack_cli_agent.core.pipeline_record import _origin_fields
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.reliability.watchrunner import watch_followup_text

_SPEC = importlib.util.spec_from_file_location(
    "criteria_eval", Path(__file__).resolve().parents[2] / "tools" / "criteria-eval.py",
)
assert _SPEC is not None and _SPEC.loader is not None
tool = importlib.util.module_from_spec(_SPEC)
sys.modules["criteria_eval"] = tool
_SPEC.loader.exec_module(tool)

OWNER = "UOWNER"
MONDAY = datetime(2026, 12, 21, tzinfo=KST).timestamp()


def _row(ts: str, question: str | None = "해줘", **fields: Any) -> dict[str, Any]:
    row = {
        "kind": "request", "channel": "C1", "thread_ts": "1.0", "message_ts": ts, "at": MONDAY + float(ts),
        "user": OWNER, "session_id": "s", "answer": f"답 {ts}", "from_bot": False, "via_app": False, **fields,
    }
    return row if question is None else {**row, "question": question}


def _audit(tmp_path: Path, rows: list[dict[str, Any]]) -> Path:
    path = tmp_path / "audit.jsonl"
    lines = [json.dumps(r, ensure_ascii=False) for r in rows]
    path.write_text("\n".join([*lines, "{broken", json.dumps({"kind": "payload"})]) + "\n", encoding="utf-8")
    return path


def test_turns_without_an_engine_session_are_read_and_retries_count_once(tmp_path: Path) -> None:
    rows = tool.request_rows(_audit(tmp_path, [
        _row("2", session_id="", model="gpt"), _row("1", None, ok=False), _row("1", "다시 해"),
    ]))
    assert [(r["message_ts"], r["question"]) for r in rows] == [("1", "다시 해"), ("2", "해줘")]


@pytest.mark.parametrize("row", [
    _row("1", from_bot=True),
    _row("1", synthetic=True),
    _row("1", via_app=True),
    _row("1", auto_resume_n=1),
    _row("1", tier="bot"),
    _row("1", CONTINUE_TEXT),
    _row("1", UNFINISHED_TEXT),
    _row("1", TIMEOUT_TEXT),
    _row("1", watch_followup_text("배포", "/out")),
    _row("1", watch_followup_text("배포", "/out", gave_up=True)),
    _row("1", "[FROM: bridge] [TO: bot] PR 머지됨"),
    _row("1", "보안 입력 `key` 저장 완료. 이어서 진행"),
    _row("1", user="UOTHER"),
])
def test_requests_the_owner_did_not_type_are_left_out(row: dict[str, Any]) -> None:
    assert tool.owner_messages([row], OWNER) == []


def test_previous_answer_comes_from_the_same_conversation() -> None:
    rows = [
        _row("1"), _row("2", thread_ts="9.0"), _row("3"),
        _row("4", channel="D1", thread_ts="4.0"), _row("5", channel="D1", thread_ts="5.0"),
    ]
    assert [m.previous for m in tool.owner_messages(rows, OWNER)] == ["", "", "답 1", "", "답 4"]


def test_week_turns_over_at_monday_midnight_in_korea() -> None:
    assert (tool.iso_week(MONDAY - 1), tool.iso_week(MONDAY)) == ("2026-W51", "2026-W52")


def test_weekly_counts_keep_the_denominator_and_what_was_not_judged() -> None:
    old = {k: v for k, v in _row("5").items() if k != "via_app"}
    messages = tool.owner_messages([_row("1"), _row("2"), _row("3", None), _row("4"), old], OWNER)
    kinds = ["지시 오해", tool.NOT_CORRECTION, tool.NO_TEXT, tool.RELAYED, tool.FAILED]
    counts = tool.weekly_counts(messages, dict(zip((m.key for m in messages), kinds, strict=True)))
    assert {k: v for k, v in counts["2026-W52"].items() if v} == {
        "요청": 4, "교정": 1, "지시 오해": 1, "대리 작성": 1, "본문 없음": 1, "판정 실패": 1, "봇 여부 미기록": 1,
    }


def test_incomplete_model_output_is_retried_then_counted_as_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [{"labels": []}, {"labels": [{"n": 1, "label": "기타"}]}]
    monkeypatch.setattr(tool, "ask_claude", lambda *_: replies.pop(0))
    messages = tool.owner_messages([_row("1"), _row("2", None)], OWNER)
    assert list(tool.classify(messages, "m", 1).values()) == [tool.NO_TEXT, "기타"]
    monkeypatch.setattr(tool, "ask_claude", lambda *_: {"labels": []})
    assert tool.classify(messages[:1], "m", 1) == {"C1/1": tool.FAILED}


def test_a_batch_that_keeps_failing_is_split_so_one_message_does_not_sink_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def ask(prompt: str, *_: Any) -> dict[str, Any]:
        n = prompt.count('"메시지"')
        return {"labels": [] if "나쁨" in prompt else [{"n": i, "label": "기타"} for i in range(1, n + 1)]}

    monkeypatch.setattr(tool, "ask_claude", ask)
    messages = tool.owner_messages([_row("1"), _row("2", "나쁨"), _row("3")], OWNER)
    assert tool.classify_batch(messages, "m") == ["기타", tool.FAILED, "기타"]


def test_score_counts_any_correction_kind_as_found() -> None:
    truth = {"a": "기타", "b": "지시 오해", "c": tool.NOT_CORRECTION, "d": tool.NOT_CORRECTION}
    result = tool.score(truth, {"a": "멈춤·넘김", "b": tool.NOT_CORRECTION, "c": "기타", "d": tool.RELAYED})
    assert (result["precision"], result["recall"], result["same_kind"]) == (0.5, 0.5, 0)


def test_sheet_is_not_overwritten_and_needs_every_label(tmp_path: Path) -> None:
    path = tmp_path / "sheet.jsonl"
    assert tool.write_sheet(path, tool.owner_messages([_row("1")], OWNER), 5) == 1
    with pytest.raises(SystemExit, match="덮어쓰지"):
        tool.write_sheet(path, [], 5)
    with pytest.raises(SystemExit, match="1건"):
        tool.read_sheet(path)


@pytest.mark.parametrize(("fields", "expected"), [
    ({}, (False, False)),
    ({"from_bot": True}, (True, False)),
    ({"extra": {AUTO_RESUME_KEY: {"n": 1}}}, (False, True)),
    ({"extra": {WATCH_FOLLOWUP_KEY: 1}}, (False, True)),
])
def test_request_row_says_who_sent_it(fields: dict[str, Any], expected: tuple[bool, bool]) -> None:
    ctx = RequestContext(channel="C1", user=OWNER, ts="1.0", thread_ts="1.0", text="hi", **fields)
    row = _origin_fields(ctx)
    assert (row["from_bot"], row["synthetic"]) == expected
