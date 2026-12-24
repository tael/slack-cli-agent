from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_fakes import FakeTranscriptBuilder
from pipeline_support import swap

from slack_cli_agent.session.manager import SessionDecision

MEET_TIMEOUT_SEC = 5.0


class _MeetingTranscript(FakeTranscriptBuilder):
    """Each read waits for the other to have started; both finish only if they overlap."""

    def __init__(self) -> None:
        super().__init__()
        self.replies_started = threading.Event()
        self.history_started = threading.Event()
        self.met: dict[str, bool] = {}
        self.recent = "unset"

    def thread_transcript(self, *args: Any, **kwargs: Any) -> str:
        self.replies_started.set()
        self.met["replies"] = self.history_started.wait(MEET_TIMEOUT_SEC)
        return super().thread_transcript(*args, **kwargs)

    def recent_roots(self, *args: Any, **kwargs: Any) -> str:
        self.history_started.set()
        self.met["history"] = self.replies_started.wait(MEET_TIMEOUT_SEC)
        return "최근 글 블록"

    def with_history(self, transcript: str, current: Any, recent: str = "") -> str:
        self.recent = recent
        return super().with_history(transcript, current)


class TestRepliesAndHistoryRunTogether:
    def test_a_turn_needing_both_reads_runs_them_at_the_same_time(self, tmp_path: Path) -> None:
        pipeline, _ = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        transcript = _MeetingTranscript()
        swap(pipeline, transcript=transcript)
        pipeline.handle(make_ctx(text="안녕?"))
        assert transcript.met == {"replies": True, "history": True}
        assert transcript.recent == "최근 글 블록"

    def test_a_resumed_turn_skips_the_channel_history(self, tmp_path: Path) -> None:
        pipeline, _ = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        transcript = _MeetingTranscript()
        transcript.history_started.set()
        swap(pipeline, transcript=transcript)
        decision = SessionDecision(session_id="s", resume=True, rebuild_full=False, after_ts="1.0")
        pipeline._prompt.build(make_ctx(text="안녕?"), "thread", decision)
        assert transcript.recent == ""
        assert "history" not in transcript.met
