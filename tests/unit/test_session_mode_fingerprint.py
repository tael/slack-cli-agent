"""The interactive owner-DM turn must not resume a session opened on `-p`.

A claude session keeps the tool schema of the turn that opened it. Live, the
owner DM session had been opened on `-p`, so after
`dm_session=interactive` was switched on every interactive turn resumed it with
an Agent tool lacking the teammate `name` parameter and spawned no teammates.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from test_engine import SETTINGS, claude_profile
from test_pipeline import build_pipeline, make_ctx, ok_response
from test_session_prompt_fingerprint import _FingerprintComposer

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.core import pipeline as pipeline_module
from slack_cli_agent.core.turn_decisions import (
    INTERACTIVE_FINGERPRINT_SUFFIX,
    session_fingerprint,
    turn_runs_interactive,
)
from slack_cli_agent.engine.claude import ClaudeEngine

DM = "D0OWNER"


class TestSessionFingerprint:
    def test_interactive_turn_gets_a_different_fingerprint(self) -> None:
        assert session_fingerprint("fp", True) == "fp" + INTERACTIVE_FINGERPRINT_SUFFIX
        assert session_fingerprint("fp", True) != session_fingerprint("fp", False)

    def test_print_turn_keeps_the_fingerprint_unchanged(self) -> None:
        assert session_fingerprint("fp", False) == "fp"

    def test_empty_fingerprint_stays_empty_so_nothing_is_compared(self) -> None:
        assert session_fingerprint("", True) == ""


class TestRunsInteractive:
    def test_matches_wants_interactive(self, tmp_path: Path) -> None:
        on = ClaudeEngine(claude_profile(tmp_path, options={"dm_session": "interactive"}), SETTINGS)
        off = ClaudeEngine(claude_profile(tmp_path, options={}), SETTINGS)
        assert on.runs_interactive(True) is True
        assert on.runs_interactive(False) is False
        assert off.runs_interactive(True) is False

    def test_only_owner_dm_turns_ask_the_engine(self, tmp_path: Path) -> None:
        pipeline, _parts = build_pipeline(responses=[ok_response()])
        pipeline._engine = ClaudeEngine(  # type: ignore[misc]
            claude_profile(tmp_path, options={"dm_session": "interactive"}), SETTINGS,
        )
        owner = Principal(user_id="UOWNER", channel=DM, trust=TrustLevel.OWNER, is_direct_message=True)
        assert turn_runs_interactive(pipeline._engine, owner, DM) is True
        assert turn_runs_interactive(pipeline._engine, owner, "C1") is False

    def test_a_non_interactive_engine_is_never_interactive(self) -> None:
        pipeline, _parts = build_pipeline(responses=[ok_response()])
        owner = Principal(user_id="UOWNER", channel=DM, trust=TrustLevel.OWNER, is_direct_message=True)
        assert turn_runs_interactive(pipeline._engine, owner, DM) is False


class TestPipelineSwitchesSession:
    def _turns(self, modes: list[bool], monkeypatch: Any) -> Any:
        composer = _FingerprintComposer()
        responses = [ok_response(session_id=f"sess-{i}") for i in range(1, len(modes) + 1)]
        pipeline, parts = build_pipeline(responses=responses, composer=composer)
        for index, mode in enumerate(modes):
            monkeypatch.setattr(pipeline_module, "turn_runs_interactive", lambda *_args, mode=mode: mode)
            pipeline.handle(make_ctx(user="UOWNER", channel=DM, ts=f"1.{index + 1}", thread_ts=f"1.{index + 1}"))
        return parts["runner"].calls

    def test_first_interactive_turn_opens_a_new_session_after_print_turns(self, monkeypatch: Any) -> None:
        _first, second, third = self._turns([False, True, True], monkeypatch)
        assert second.resume is False
        assert second.session_id != "sess-1"
        assert third.resume is True
        assert third.session_id == "sess-2"

    def test_print_turns_keep_resuming_as_before(self, monkeypatch: Any) -> None:
        _first, second = self._turns([False, False], monkeypatch)
        assert second.resume is True
        assert second.session_id == "sess-1"
