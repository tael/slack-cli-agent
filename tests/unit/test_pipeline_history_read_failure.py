"""A failed history read must not advance the session's last_seen_ts."""

from __future__ import annotations

from typing import Any

from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_fakes import FakeTranscriptBuilder
from pipeline_support import swap

from slack_cli_agent.core.session_turns import session_key


def _seen(pipeline: Any, key: Any) -> str:
    record = pipeline._sessions._store.get(key)
    assert record is not None
    return str(record.last_seen_ts)


def test_failed_read_keeps_last_seen_ts_and_next_turn_reads_again() -> None:
    pipeline, _ = build_pipeline(responses=[ok_response() for _ in range(3)])
    transcript = FakeTranscriptBuilder()
    swap(pipeline, transcript=transcript)
    key = session_key(make_ctx(), "thread")

    pipeline.handle(make_ctx(ts="1700000001.000100"))
    first = _seen(pipeline, key)
    assert first == "1700000001.000100"

    transcript.read_ok = False
    pipeline.handle(make_ctx(ts="1700000002.000100", thread_ts="1700000001.000100"))
    assert _seen(pipeline, key) == first

    transcript.read_ok = True
    pipeline.handle(make_ctx(ts="1700000003.000100", thread_ts="1700000001.000100"))
    assert transcript.calls[-1]["after_ts"] == first
    assert _seen(pipeline, key) == "1700000003.000100"
