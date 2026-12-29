"""A turn that lands on the fallback engine after a switch must still carry the thread.

The session manager hands a resumed session an incremental prompt (only the
messages after the last one seen). The fallback engine opens a new session, so
that prompt alone leaves it without the earlier conversation.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pipeline_builders import build_pipeline, fail_response, make_ctx, ok_response
from pipeline_fakes import FakeTranscriptBuilder
from pipeline_support import swap
from test_engine import SETTINGS, claude_profile, codex_profile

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
    swap(pipeline, transcript=transcript)
    swap(pipeline, engine=fallback, invoker=FallbackInvoker(fallback))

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
        swap(pipeline, engine=fallback, invoker=FallbackInvoker(fallback))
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


SECOND_MESSAGE = "second question"
SECOND_REPLY = "second"
THIRD_MESSAGE = "third question"


class _Thread:
    """A claude-primary pipeline whose turns can be driven one message at a time."""

    def __init__(self, tmp_path: Path, responses: list[EngineResponse], primary: str = "claude") -> None:
        self.runner = _RecordingRunner(responses)
        engines = [
            ClaudeEngine(claude_profile(tmp_path, options={}), SETTINGS),
            CodexEngine(codex_profile(tmp_path), SETTINGS),
        ]
        if primary == "codex":
            engines.reverse()
        self.fallback = FallbackEngine(
            engines[0], engines[1], EngineSwitcher(tmp_path / "engine_state.json"), self.runner,
        )
        self.pipeline, _parts = build_pipeline(responses=[], tmp_path=tmp_path)
        self.transcript = _ThreadTranscript()
        swap(self.pipeline, transcript=self.transcript)
        swap(self.pipeline, engine=self.fallback, invoker=FallbackInvoker(self.fallback))

    def say(self, ts: str, text: str) -> None:
        self.transcript.lines.append((ts, text))
        self.pipeline.handle(make_ctx(channel=CHANNEL, ts=ts, thread_ts=THREAD, text=text))

    def switch(self) -> None:
        self.fallback.switcher.begin_switch("limit")
        self.fallback.switcher.approve()


def _limit_response() -> EngineResponse:
    # claude reads the first mark, codex the second.
    return replace(fail_response("usage_limit"), raw={
        "usage_limit": {"detail": "limit"}, "stderr": "workspace is out of credits",
    })


class TestLaterTurnsOnTheSecondary:
    def test_second_secondary_turn_resumes_the_first_one(self, tmp_path: Path) -> None:
        thread = _Thread(tmp_path, [
            ok_response(body=FIRST_REPLY, session_id="claude-sess"),
            ok_response(body=SECOND_REPLY, session_id="codex-sess"),
            ok_response(body="third", session_id="codex-sess"),
        ])
        thread.say("1700000001.000100", FIRST_MESSAGE)
        thread.switch()
        thread.say("1700000001.000300", SECOND_MESSAGE)
        thread.say("1700000001.000500", THIRD_MESSAGE)

        engine, third = thread.runner.calls[-1]
        assert engine == "codex"
        assert third.resume is True
        assert third.session_id == "codex-sess"
        assert FIRST_MESSAGE not in third.prompt
        assert THIRD_MESSAGE in third.prompt

    def test_a_switch_inside_a_turn_carries_the_thread_and_is_resumed_next(self, tmp_path: Path) -> None:
        thread = _Thread(tmp_path, [
            ok_response(body=FIRST_REPLY, session_id="claude-sess"),
            _limit_response(),
            ok_response(body="OK", session_id="probe-sess"),
            ok_response(body=SECOND_REPLY, session_id="codex-sess"),
            ok_response(body="third", session_id="codex-sess"),
        ])
        thread.say("1700000001.000100", FIRST_MESSAGE)
        thread.say("1700000001.000300", SECOND_MESSAGE)
        engine, switching = thread.runner.calls[-1]
        assert engine == "codex"
        assert switching.resume is False
        assert switching.session_id is None
        assert FIRST_MESSAGE in switching.prompt

        thread.say("1700000001.000500", THIRD_MESSAGE)

        engine, third = thread.runner.calls[-1]
        assert engine == "codex"
        assert third.resume is True
        assert third.session_id == "codex-sess"

    def test_a_recovered_primary_gets_the_whole_thread(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        thread = _Thread(tmp_path, [
            ok_response(body=FIRST_REPLY, session_id="claude-sess"),
            ok_response(body=SECOND_REPLY, session_id="codex-sess"),
            ok_response(body="third", session_id="claude-new"),
        ])
        thread.say("1700000001.000100", FIRST_MESSAGE)
        thread.switch()
        thread.say("1700000001.000300", SECOND_MESSAGE)
        monkeypatch.setattr(thread.fallback.switcher, "probe_slot", lambda _now: nullcontext(True))
        thread.say("1700000001.000500", THIRD_MESSAGE)

        engine, third = thread.runner.calls[-1]
        assert engine == "claude"
        assert third.resume is False
        assert third.session_id is None
        assert FIRST_MESSAGE in third.prompt

    def test_a_switch_to_claude_inside_a_turn_is_resumed_next(self, tmp_path: Path) -> None:
        thread = _Thread(tmp_path, [
            ok_response(body=FIRST_REPLY, session_id="codex-sess"),
            _limit_response(),
            ok_response(body="OK", session_id="probe-sess"),
            ok_response(body=SECOND_REPLY, session_id="claude-sess"),
            ok_response(body="third", session_id="claude-sess"),
        ], primary="codex")
        thread.say("1700000001.000100", FIRST_MESSAGE)
        thread.say("1700000001.000300", SECOND_MESSAGE)
        thread.say("1700000001.000500", THIRD_MESSAGE)

        engine, third = thread.runner.calls[-1]
        assert engine == "claude"
        assert third.resume is True
        assert third.session_id == "claude-sess"
