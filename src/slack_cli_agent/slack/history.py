"""Slack's conversations_history can return ok=True with an empty
`messages` list. A timestamp with 7 decimal digits sent as `oldest`
makes Slack silently return an empty list, indistinguishable from a
channel that's genuinely empty.

Retrying alone can't tell the two apart: a channel with no messages in
the window returns empty on every try, so retries read as "couldn't
tell" forever. A probe read without `oldest` settles it — it can't hit
the malformed-timestamp path, so whatever it returns is the channel's
real newest message.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import HistoryUnavailable
from slack_cli_agent.slack.call_errors import SLACK_REPLY_ERRORS


class HistoryReader:
    def __init__(
        self,
        client: Any,
        settings: RuntimeSettings,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._settings = settings
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last_call = 0.0

    def slack_ts(self, value: Any) -> str:
        """Formats a time.time() value as Slack's 6-decimal timestamp.

        str(time.time()) can round-trip to 7 decimal digits; sending
        that as oldest gets back an empty list with ok=True, which
        reads as "no messages" instead of "malformed timestamp".
        """
        return f"{float(value):.6f}"

    def wait_history_slot(self) -> None:
        """Throttles history calls — better to avoid the empty response than retry after it."""
        with self._lock:
            gap = self._clock() - self._last_call
            min_interval = self._settings.history_min_interval_sec
            if gap < min_interval:
                self._sleep(min_interval - gap)
            self._last_call = self._clock()

    def _nothing_after(self, channel: str, oldest: str) -> bool:
        """True only when the channel's newest message is confirmed not newer
        than `oldest`, which the window excludes. An empty or failed probe
        stays undecidable."""
        self.wait_history_slot()
        try:
            res = self._client.conversations_history(channel=channel, limit=1)
            msgs = res.get("messages") or []
            return bool(msgs) and float(msgs[0].get("ts") or 0) <= float(oldest)
        except (*SLACK_REPLY_ERRORS, ValueError):  # a failed probe keeps the old "can't tell"
            return False

    def _read_window(self, channel: str, oldest: str, limit: int) -> list[dict[str, Any]]:
        """Reads the window newest first, following the cursor.

        With `oldest` alone Slack returns the page right after `oldest`,
        so a window holding more than one page never shows its newest
        messages. Pinning `latest` to now makes the first page the newest
        one, and the cursor fills in the rest up to history_max_pages.
        """
        latest = self.slack_ts(self._clock())
        out: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(max(1, self._settings.history_max_pages)):
            self.wait_history_slot()
            params: dict[str, Any] = {
                "channel": channel, "oldest": oldest, "latest": latest, "limit": limit,
            }
            if cursor:
                params["cursor"] = cursor
            res = self._client.conversations_history(**params)
            out.extend(res.get("messages") or [])
            meta = res.get("response_metadata") or {}
            cursor = (meta.get("next_cursor") or "") if res.get("has_more") else ""
            if not cursor:
                break
        return out

    def read_history(self, channel: str, oldest: str, limit: int) -> list[dict[str, Any]]:
        """Reads channel history, retrying rather than trusting an
        empty result.

        Raises HistoryUnavailable instead of returning None on
        repeated empty reads, so an actually-empty history and
        "couldn't tell" are distinguishable by type.

        The first empty read is checked against a probe read, so a
        channel that simply has nothing in the window returns an empty
        list without the retries and their pauses.
        """
        empty = 0
        tries = self._settings.history_read_tries
        for attempt in range(tries):
            msgs = self._read_window(channel, oldest, limit)
            if msgs:
                return msgs
            empty += 1
            # Ask for the newest message without `oldest` -- that sidesteps the
            # malformed-oldest glitch the retry guards against. If nothing is
            # newer than the window start, the empty read was true.
            if attempt == 0 and self._nothing_after(channel, oldest):
                return []
            if attempt < tries - 1:
                self._sleep(self._settings.history_read_pause_sec)
        raise HistoryUnavailable(
            f"{channel} 기록이 {empty}번 내리 비어 있다. 없다고 단정하지 않는다."
        )

