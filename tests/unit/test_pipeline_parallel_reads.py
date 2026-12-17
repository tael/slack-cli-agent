from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from test_pipeline import FakeTranscriptBuilder, build_pipeline, make_ctx, ok_response

from slack_cli_agent.session.manager import SessionDecision


class _SlowTranscript(FakeTranscriptBuilder):
    DELAY = 0.4

    def thread_transcript(self, *args: Any, **kwargs: Any) -> str:
        time.sleep(self.DELAY)
        return super().thread_transcript(*args, **kwargs)

    def recent_roots(self, *args: Any, **kwargs: Any) -> str:
        time.sleep(self.DELAY)
        self.recent_args = (args, kwargs)
        return "최근 글 블록"

    def with_history(self, transcript: str, current: Any, recent: str = "") -> str:
        self.recent = recent
        return super().with_history(transcript, current)


class TestRepliesAndHistoryRunTogether:
    def _run(self, tmp_path: Path) -> tuple[float, _SlowTranscript]:
        pipeline, _ = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        slow = _SlowTranscript()
        pipeline._transcript = slow
        started = time.monotonic()
        pipeline.handle(make_ctx(text="안녕?"))
        return time.monotonic() - started, slow

    def test_a_turn_needing_both_reads_waits_for_the_slower_one_only(self, tmp_path: Path) -> None:
        elapsed, slow = self._run(tmp_path)
        assert slow.recent == "최근 글 블록"
        assert elapsed < 0.75

    def test_a_resumed_turn_skips_the_channel_history(self, tmp_path: Path) -> None:
        pipeline, _ = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        slow = _SlowTranscript()
        slow.recent = "unset"
        pipeline._transcript = slow
        decision = SessionDecision(session_id="s", resume=True, rebuild_full=False, after_ts="1.0")
        pipeline._build_prompt(make_ctx(text="안녕?"), "thread", decision)
        assert slow.recent == ""
