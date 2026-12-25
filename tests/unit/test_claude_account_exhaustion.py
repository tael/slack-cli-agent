"""Every configured Claude account out of its limit, with and without an engine fallback."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest
from test_application import FakeSlackClient
from test_engine import SETTINGS, FakeCompleted, pass_policy, profile_with

from slack_cli_agent.core.application import Application
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.engine.base import EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.claude_accounts import ClaudeAccountRotation, _RotatingRunner
from slack_cli_agent.engine.claude_limit_reset import reset_epoch
from slack_cli_agent.engine.runner import DirectInvoker, EngineRunner

NOW = datetime(2030, 1, 1, 10, 0, tzinfo=KST).timestamp()


def _at(month: int, day: int, hour: int) -> float:
    return datetime(2030, month, day, hour, 0, tzinfo=KST).timestamp()


@pytest.mark.parametrize(("text", "expected"), [
    ("You've hit your weekly limit · resets Jan 4, 9am (Asia/Seoul)", _at(1, 4, 9)),
    ("You've hit your weekly limit · resets Jan 4 at 9am", _at(1, 4, 9)),
    ("You've hit your daily limit · resets 13:00", _at(1, 1, 13)),
])
def test_reads_dated_and_24_hour_reset_times(text: str, expected: float) -> None:
    assert reset_epoch(text, NOW) == expected


def test_a_dated_reset_more_than_a_week_ahead_is_not_trusted() -> None:
    assert reset_epoch("limit · resets Dec 25, 9am", NOW) is None


def _limited(resets: str) -> FakeCompleted:
    payload = {"type": "result", "subtype": "success", "is_error": True, "session_id": None,
               "result": f"You've hit your weekly limit · resets {resets}", "api_error_status": 429}
    return FakeCompleted(stdout=json.dumps(payload), returncode=1)


def _answered() -> FakeCompleted:
    return FakeCompleted(stdout=json.dumps({"type": "result", "result": "answer"}), returncode=0)


class _SubprocessClaude(ClaudeEngine):
    """No engine-owned transport, so every call goes to the fake runner and never to the real CLI."""

    def transport_for(self, request: EngineRequest) -> None:
        return None


class _Setup:
    def __init__(self, tmp_path: Path, replies: list[FakeCompleted], current: str = "first") -> None:
        profile = profile_with({"type": "claude", "binary": "claude", "model": "m"}, tmp_path=tmp_path)
        self.engine = _SubprocessClaude(profile, SETTINGS)
        self.account_file = tmp_path / "account"
        self.account_file.write_text(current + "\n")
        self.seen: list[str] = []
        self.notices: list[str] = []
        self.now = NOW
        queue = iter(replies)

        def run(cmd, cwd, timeout, env=None):
            self.seen.append(self.account_file.read_text().strip())
            return next(queue)

        runner = EngineRunner(SETTINGS, subprocess_runner=run, environment_policy=pass_policy())
        rotation = ClaudeAccountRotation(
            ("first", "second"), self.account_file, tmp_path / "state.json", clock=lambda: self.now,
        )
        self.invoker = DirectInvoker(
            _RotatingRunner(runner, self.engine, rotation), self.engine,
            notify=self.notices.append, clock=lambda: self.now,
        )

    def invoke(self):
        return self.invoker.invoke(EngineRequest(
            prompt="p", system_prompt="", session_id=None, resume=False,
            model=None, effort="", workdir=Path("/tmp"),
        ))


def test_without_a_fallback_engine_the_second_account_answers(tmp_path: Path) -> None:
    setup = _Setup(tmp_path, [_limited("3pm"), _answered()])
    assert setup.invoke().body == "answer"
    assert setup.seen == ["first", "second"]
    assert setup.notices == []


def test_a_limited_later_account_wraps_around_to_an_earlier_one(tmp_path: Path) -> None:
    setup = _Setup(tmp_path, [_limited("3pm"), _answered()], current="second")
    assert setup.invoke().ok
    assert setup.seen == ["second", "first"]


def test_all_accounts_limited_reports_the_earliest_reset_and_stops(tmp_path: Path) -> None:
    setup = _Setup(tmp_path, [_limited("Jan 5, 9am"), _limited("Jan 3, 9am")])
    response = setup.invoke()
    assert setup.seen == ["first", "second"]
    assert not response.ok
    assert "01-03 09:00 KST" in response.body
    assert len(setup.notices) == 1
    assert "01-03 09:00 KST" in setup.notices[0]


def test_the_owner_is_told_once_until_the_reset(tmp_path: Path) -> None:
    setup = _Setup(tmp_path, [_limited("3pm")] * 6)
    setup.invoke()
    setup.now += 1900
    setup.invoke()
    assert len(setup.notices) == 1
    setup.now = _at(1, 1, 16)
    setup.invoke()
    assert len(setup.notices) == 2


def test_an_application_without_a_fallback_engine_rotates_accounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_file = tmp_path / "account"
    account_file.write_text("second\n")
    monkeypatch.setenv("CLAUDE_ACCOUNT_FILE", str(account_file))
    profile = profile_with(
        {"type": "claude", "binary": "claude", "model": "m", "options": {"accounts": ["first", "second"]}},
        tmp_path=tmp_path,
    )
    app = Application(profile, FakeSlackClient())
    assert app.engine_invoker.turn_account() == "second"
