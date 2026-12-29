"""A failed history read must not advance the session's last_seen_ts."""

from __future__ import annotations

from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_fakes import FakeTranscriptBuilder
from pipeline_support import swap

from slack_cli_agent.core.session_turns import session_key


def test_failed_read_keeps_last_seen_ts_and_next_turn_reads_again() -> None:
    pipeline, _ = build_pipeline(responses=[ok_response() for _ in range(3)])
    transcript = FakeTranscriptBuilder()
    swap(pipeline, transcript=transcript)
    key = session_key(make_ctx(), "thread")

    pipeline.handle(make_ctx(ts="1700000001.000100"))
    first = pipeline._sessions._store.get(key).last_seen_ts  # type: ignore[attr-defined]
    assert first == "1700000001.000100"

    transcript.read_ok = False
    pipeline.handle(make_ctx(ts="1700000002.000100", thread_ts="1700000001.000100"))
    assert pipeline._sessions._store.get(key).last_seen_ts == first  # type: ignore[attr-defined]

    transcript.read_ok = True
    pipeline.handle(make_ctx(ts="1700000003.000100", thread_ts="1700000001.000100"))
    assert transcript.calls[-1]["after_ts"] == first
    assert pipeline._sessions._store.get(key).last_seen_ts == "1700000003.000100"  # type: ignore[attr-defined]
