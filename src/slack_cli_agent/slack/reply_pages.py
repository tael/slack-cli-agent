"""Pages through one thread's replies."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any


def reply_pages(client: Any, query: dict[str, Any], max_pages: int) -> Iterator[list[dict[str, Any]]]:
    """Yields up to `max_pages` pages of replies, each possibly repeating the parent.

    `query` holds channel, ts, limit and an optional `oldest`, which is
    inclusive. Slack drops one reply per page boundary when a cursor is
    combined with `oldest`, so such a read advances `oldest` past the last
    reply instead.
    """
    kwargs = dict(query)
    oldest = kwargs.pop("oldest", None)
    if oldest:
        kwargs.update(oldest=oldest, inclusive=True)
    for _ in range(max(1, max_pages)):
        resp = client.conversations_replies(**kwargs)
        page = resp.get("messages") or []
        yield page
        if not resp.get("has_more"):
            return
        if oldest:
            replies = [str(m["ts"]) for m in page if m.get("ts") and m["ts"] != query["ts"]]
            if not replies:
                return
            kwargs = {**kwargs, "oldest": max(replies, key=float), "inclusive": False}
        else:
            cursor = (resp.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                return
            kwargs = {**kwargs, "cursor": cursor}
