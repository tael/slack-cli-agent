"""conversations_replies over one thread, served oldest-first as Slack's API
reference documents.

Every page opens with the parent, which counts toward `limit`; the replies
follow oldest first, with a cursor for the rest. `oldest` bounds the replies
and is exclusive unless `inclusive` is set, and an `oldest` with more than 6
decimals reads back empty, as it does on Slack.
"""

from __future__ import annotations

from typing import Any


class ThreadRepliesClient:
    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self.messages = sorted(messages, key=lambda m: float(m["ts"]))
        self.replies_calls: list[dict[str, Any]] = []

    def _replies(self, thread_ts: str, oldest: Any, inclusive: bool) -> list[dict[str, Any]]:
        replies = [m for m in self.messages if m["ts"] != thread_ts]
        if oldest is None:
            return replies
        if len(str(oldest).partition(".")[2]) > 6:
            return []
        bound = float(oldest)
        return [
            m for m in replies
            if float(m["ts"]) > bound or (inclusive and float(m["ts"]) == bound)
        ]

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        self.replies_calls.append(kwargs)
        parent = [m for m in self.messages if m["ts"] == kwargs["ts"]]
        replies = self._replies(kwargs["ts"], kwargs.get("oldest"), bool(kwargs.get("inclusive")))
        start = int(kwargs.get("cursor") or 0)
        end = start + int(kwargs.get("limit") or 1000) - len(parent)
        page = parent + replies[start:end]
        resp: dict[str, Any] = {"ok": True, "messages": page, "has_more": end < len(replies)}
        if end < len(replies):
            resp["response_metadata"] = {"next_cursor": str(end)}
        return resp
