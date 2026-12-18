"""A turn that lands on the fallback engine after a switch must still carry the thread.

The session manager hands a resumed session an incremental prompt (only the
messages after the last one seen). The fallback engine opens a new session, so
that prompt alone leaves it without the earlier conversation.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from pipeline_fakes import FakeTranscriptBuilder
from test_engine import SETTINGS, claude_profile, codex_profile
from test_pipeline import build_pipeline, make_ctx, ok_response

from slack_cli_agent.core.turn_decisions import legacy_session_names
from slack_cli_agent.engine.base import EngineRequest, EngineResponse
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine, FallbackInvoker
from slack_cli_agent.engine.switcher import EngineSwitcher
from slack_cli_agent.session.ports import SessionKey, SessionRecord, SessionScope

CHANNEL = "C1"
THREAD = "1700000001.000100"
FIRST_MESSAGE = "FIRST-TURN-MESSAGE"
FIRST_REPLY = "FIRST-TURN-REPLY"


class _ThreadTranscript(FakeTranscriptBuilder):
    """Renders the thread like the real builder: after_ts keeps only newer lines."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[tuple[str, str]] = []

    def thread_transcript(
        self, channel: str, thread_ts: str, before_ts: str, scope: str = "thread",
        after_ts: str | None = None, exclude_self: bool = False,
    ) -> str:
        super().thread_transcript(channel, thread_ts, before_ts, scope, after_ts, exclude_self)
        kept = [
            text for ts, text in self.lines
            if ts < before_ts and (after_ts is None or ts > after_ts)
        ]
        return "\n".join(kept)

    def with_history(self, transcript: str, current: Any, recent: str = "") -> str:
        return super().with_history(transcript, current)


class _RecordingRunner(EngineRunner):
    def __init__(self, responses: list[EngineResponse]) -> None:
        super().__init__(SETTINGS)
        self._responses = list(responses)
        self.calls: list[tuple[str, EngineRequest]] = []

    def run(self, engine: Any, request: EngineRequest, *_args: Any, **_kwargs: Any) -> EngineResponse:
        self.calls.append((engine.name, request))
        return self._responses.pop(0)


def _two_turns(tmp_path: Path) -> tuple[_RecordingRunner, FallbackEngine]:
    inner = _RecordingRunner([
        ok_response(body=FIRST_REPLY, session_id="claude-sess"),
        ok_response(body="second", session_id="codex-sess"),
    ])
    primary = ClaudeEngine(claude_profile(tmp_path, options={}), SETTINGS)
    secondary = CodexEngine(codex_profile(tmp_path), SETTINGS)
    fallback = FallbackEngine(primary, secondary, EngineSwitcher(tmp_path / "engine_state.json"), inner)
    pipeline, _parts = build_pipeline(responses=[], tmp_path=tmp_path)
    transcript = _ThreadTranscript()
    pipeline._transcript = transcript  # type: ignore[misc]
    pipeline._engine = fallback  # type: ignore[misc]
    pipeline._invoker = FallbackInvoker(fallback)  # type: ignore[misc]

    transcript.lines.append(("1700000001.000100", FIRST_MESSAGE))
    pipeline.handle(make_ctx(channel=CHANNEL, ts="1700000001.000100", thread_ts=THREAD, text=FIRST_MESSAGE))
    transcript.lines.append(("1700000001.000200", FIRST_REPLY))
    fallback.switcher.begin_switch("limit")
    fallback.switcher.approve()
    pipeline.handle(make_ctx(channel=CHANNEL, ts="1700000001.000300", thread_ts=THREAD, text="second question"))
    return inner, fallback


class TestFirstTurnAfterSwitch:
    def test_secondary_gets_a_new_session(self, tmp_path: Path) -> None:
        inner, _fallback = _two_turns(tmp_path)
        (first_engine, first), (second_engine, second) = inner.calls
        assert first_engine == "claude"
        assert second_engine == "codex"
        assert second.resume is False
        assert second.session_id is None
        assert first.resume is False

    def test_secondary_prompt_carries_the_earlier_thread(self, tmp_path: Path) -> None:
        inner, _fallback = _two_turns(tmp_path)
        _first, (_engine, second) = inner.calls
        assert "second question" in second.prompt
        assert FIRST_MESSAGE in second.prompt


class TestLegacyFallbackNamedRows:
    def test_unswitched_engine_lists_the_legacy_name(self, tmp_path: Path) -> None:
        primary = ClaudeEngine(claude_profile(tmp_path, options={}), SETTINGS)
        secondary = CodexEngine(codex_profile(tmp_path), SETTINGS)
        fresh = FallbackEngine(
            primary, secondary, EngineSwitcher(tmp_path / "fresh_state.json"), _RecordingRunner([]),
        )
        assert legacy_session_names(fresh) == ("fallback",)

    def test_an_approved_switch_does_not_list_the_legacy_name(self, tmp_path: Path) -> None:
        _inner, fallback = _two_turns(tmp_path)
        assert fallback.serving_name() == "codex"
        assert legacy_session_names(fallback) == ()

    def test_plain_engine_lists_none(self, tmp_path: Path) -> None:
        assert legacy_session_names(ClaudeEngine(claude_profile(tmp_path, options={}), SETTINGS)) == ()

    def test_legacy_row_resumes_before_a_switch_and_not_after(self, tmp_path: Path) -> None:
        primary = ClaudeEngine(claude_profile(tmp_path, options={}), SETTINGS)
        secondary = CodexEngine(codex_profile(tmp_path), SETTINGS)
        inner = _RecordingRunner([ok_response(body="a", session_id="claude-sess")])
        fallback = FallbackEngine(primary, secondary, EngineSwitcher(tmp_path / "engine_state.json"), inner)
        pipeline, _parts = build_pipeline(responses=[], tmp_path=tmp_path)
        pipeline._engine = fallback  # type: ignore[misc]
        pipeline._invoker = FallbackInvoker(fallback)  # type: ignore[misc]
        sessions = pipeline._sessions
        key = SessionKey(scope=SessionScope.THREAD, key=f"{CHANNEL}:{THREAD}")
        sessions._store.put(SessionRecord(  # type: ignore[attr-defined]
            scope=key.scope, key=key.key, session_id="legacy-sid", engine="fallback",
            created_at=1.0, last_seen_ts="", updated_at=sessions._now(),  # type: ignore[attr-defined]
        ))
        before = sessions.resolve(
            key, fallback.serving_name(), legacy_engines=legacy_session_names(fallback),
        )
        assert before.resume is True
        fallback.switcher.begin_switch("limit")
        fallback.switcher.approve()
        after = sessions.resolve(
            key, fallback.serving_name(), legacy_engines=legacy_session_names(fallback),
        )
        assert after.resume is False
