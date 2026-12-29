"""Stand-ins for the pipeline's transcript, engine runner and reaction ports."""

from __future__ import annotations

from typing import Any, Protocol

from slack_cli_agent.engine.base import Engine, EngineRequest, EngineResponse
from slack_cli_agent.slack.transcript import TranscriptRead


class _Transcribes(Protocol):
    read_ok: bool

    def thread_transcript(self, *args: Any, **kwargs: Any) -> str: ...


class ReadViaTranscript:
    """read_thread answered from the class's own thread_transcript."""

    read_ok = True

    def read_thread(self: _Transcribes, *args: Any, **kwargs: Any) -> TranscriptRead:
        body = self.thread_transcript(*args, **kwargs)
        return TranscriptRead(body=body, read_ok=self.read_ok)


class FakeTranscriptBuilder(ReadViaTranscript):
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def thread_transcript(
        self, channel, thread_ts, before_ts, scope="thread", after_ts=None, exclude_self=False
    ) -> str:
        self.calls.append(
            {"channel": channel, "thread_ts": thread_ts, "before_ts": before_ts,
             "scope": scope, "after_ts": after_ts, "exclude_self": exclude_self}
        )
        return ""

    def recent_roots(
        self, channel: str, current_ts: str, exclude_ts: frozenset[str] = frozenset(), light: bool = False
    ) -> str:
        return ""

    def with_history(self, transcript: str, current: Any, recent: str = "") -> str:
        self.current = current
        # Mirrors the real builder: the head is put on here, so a pipeline that
        # hands over a bare body fails instead of passing silently.
        tagged = f"[00:00:00 {current.user}]\n{current.body}"
        if not transcript:
            return tagged
        return f"{transcript}\n\n{tagged}"


class FakeEngineRunner:

    def __init__(self, responses: list[EngineResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[EngineRequest] = []

    def run(self, engine: Engine, request: EngineRequest) -> EngineResponse:
        self.calls.append(request)
        if not self._responses:
            raise AssertionError("FakeEngineRunner 에 남은 캔 응답이 없다")
        return self._responses.pop(0)

    def warm_up(self, engine: Engine, request: EngineRequest) -> None:
        pass

    def cancel_warm(self, request_id: str) -> None:
        pass


class FakeReactions:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str]] = []

    def mark_processing(self, channel: str, ts: str) -> None:
        self.events.append(("processing", channel, ts))

    def mark_done(self, channel: str, ts: str) -> None:
        self.events.append(("done", channel, ts))

    def mark_failed(self, channel: str, ts: str) -> None:
        self.events.append(("failed", channel, ts))

    def mark_silent(self, channel: str, ts: str) -> None:
        self.events.append(("silent", channel, ts))

    def mark_watch(self, channel: str, ts: str) -> None:
        self.events.append(("watch", channel, ts))

    def clear_watch(self, channel: str, ts: str) -> object:
        return None
