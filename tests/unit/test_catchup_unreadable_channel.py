"""One channel the bot cannot read must not stop catch-up for the others.

Aoi ran from 12-10 16:57 with a registered channel it was not a member of.
conversations.history raised not_in_channel there, the exception left sweep(),
and every catch-up round failed for all channels: 3,487 times in two days.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from identity_support import fake_identity
from slack_sdk.errors import SlackApiError

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.observability.notices import NoticeCatalog
from slack_cli_agent.reliability.catchup import CatchupService
from slack_cli_agent.slack.gate import ResponseGate


class _Response(dict):
    def __init__(self, error: str) -> None:
        super().__init__(ok=False, error=error)


class _History:
    def __init__(self, failing: dict[str, Exception], history: dict[str, list[Mapping[str, Any]]]) -> None:
        self._failing = failing
        self._history = history

    def read_history(self, channel, oldest, limit):
        if channel in self._failing:
            raise self._failing[channel]
        return self._history.get(channel, [])

    def read_thread(self, channel, thread_ts, limit, oldest=None):
        return []

    def read_full_thread(self, channel, thread_ts, page_size):
        return []


def _service(history: _History) -> CatchupService:
    return CatchupService(
        history=history,
        gate=ResponseGate(),
        notices=NoticeCatalog(),
        settings=RuntimeSettings(),
        identity=fake_identity(user_id="U_BOT", bot_id="B_BOT"),
        now=lambda: 100_000.0,
        started_at=0.0,
        is_bot=lambda _uid: False,
    )


ASK = {"ts": "99000.0", "user": "U_HUMAN", "text": "<@U_BOT> 이거 봐 줘"}


def _api_error(code: str) -> SlackApiError:
    return SlackApiError(message="failed", response=_Response(code))


def test_a_channel_the_bot_is_not_in_is_skipped_and_the_rest_are_swept() -> None:
    history = _History({"C_GONE": _api_error("not_in_channel")}, {"C_OK": [ASK]})

    report = _service(history).sweep(["C_GONE", "C_OK"], 3600)

    assert [c.ts for c in report.missed] == ["99000.0"]
    assert report.unchecked_channels == []


def test_any_other_read_failure_leaves_that_channel_for_retry() -> None:
    history = _History({"C_FLAKY": _api_error("ratelimited")}, {"C_OK": [ASK]})

    report = _service(history).sweep(["C_FLAKY", "C_OK"], 3600)

    assert [c.ts for c in report.missed] == ["99000.0"]
    assert report.unchecked_channels == ["C_FLAKY"]
