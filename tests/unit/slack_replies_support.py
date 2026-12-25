"""conversations_replies over one thread, paged the way Slack serves it.

Every page is in ascending order and opens with the parent, which does not
count toward `limit`. Without `oldest` the first page holds the newest replies
and the cursor walks back; with `oldest` the first page starts right after that
bound and the cursor walks forward. `oldest` is exclusive unless `inclusive` is
set, and an `oldest` with more than 6 decimals reads back empty. Following a
cursor together with `oldest` loses one reply at every page boundary.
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
        served = int(kwargs.get("cursor") or 0)
        limit = int(kwargs.get("limit") or 1000)
        if served and kwargs.get("oldest") is not None:
            served += 1
        end = served + limit
        if kwargs.get("oldest") is None:
            page = parent + replies[max(0, len(replies) - end):len(replies) - served]
        else:
            page = parent + replies[served:end]
        resp: dict[str, Any] = {"ok": True, "messages": page, "has_more": end < len(replies)}
        if end < len(replies):
            resp["response_metadata"] = {"next_cursor": str(end)}
        return resp
