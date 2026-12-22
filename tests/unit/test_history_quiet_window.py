"""A DM window that starts at the newest post reads as empty at once."""

from __future__ import annotations

from typing import Any

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.slack.history import HistoryReader


class _Client:
    def __init__(self, latest: str) -> None:
        self._latest = latest
        self.calls: list[dict[str, Any]] = []

    def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"ok": True, "messages": [] if "oldest" in kwargs else [{"ts": self._latest}]}


def test_window_starting_at_the_latest_post_is_quiet_without_retries() -> None:
    client = _Client("100.000000")
    sleeps: list[float] = []
    reader = HistoryReader(client, RuntimeSettings(), clock=lambda: 200.0, sleep=sleeps.append)
    assert reader.read_history("D1", "100.000000", 40) == []
    assert len(client.calls) == 2
    assert sum(sleeps) <= RuntimeSettings().history_min_interval_sec
