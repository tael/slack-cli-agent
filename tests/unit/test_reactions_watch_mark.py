"""Watch mark removal: target ts and failure logging."""

from __future__ import annotations

import logging

from slack_sdk.errors import SlackClientError

from slack_cli_agent.slack.reactions import ReactionMarker


class RecordingClient:
    def __init__(self, error: Exception | None = None) -> None:
        self.removed: list[tuple[str, str, str]] = []
        self._error = error

    def reactions_add(self, *, channel, timestamp, name):
        return None

    def reactions_remove(self, *, channel, timestamp, name):
        self.removed.append((channel, timestamp, name))
        if self._error is not None:
            raise self._error


def test_clear_watch_removes_only_mag_from_the_given_ts() -> None:
    client = RecordingClient()

    assert ReactionMarker(client).clear_watch("C1", "1.5") is True

    assert client.removed == [("C1", "1.5", "mag")]


def test_remove_failure_is_logged_as_warning(caplog) -> None:
    marker = ReactionMarker(RecordingClient(SlackClientError("ratelimited")))

    with caplog.at_level(logging.DEBUG):
        assert marker.remove("C1", "1.5", "mag") is False

    levels = [r.levelno for r in caplog.records if "이모지 제거 실패" in r.getMessage()]
    assert levels == [logging.WARNING]


def test_no_reaction_stays_at_debug_level(caplog) -> None:
    marker = ReactionMarker(RecordingClient(SlackClientError("no_reaction")))

    with caplog.at_level(logging.DEBUG):
        assert marker.remove("C1", "1.5", "mag") is True

    assert not [r for r in caplog.records if r.levelno >= logging.INFO]
