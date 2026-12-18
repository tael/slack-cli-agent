"""Window-based grouping shared by the admin-channel notifiers.

State is a mapping key -> {thread_ts, first_ts, last_ts, count}. The first
event of a key opens a new message; repeats inside the window are appended to
that message's thread.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

#: post(thread_ts, text) -> ts of the posted message; "" thread_ts is top-level.
#: Returns "" or None when the message only reached a place without threads.
Poster = Callable[[str, str], "str | None"]
#: Same, with the Block Kit payload as a third argument; `text` is then only
#: the notification and search fallback.
BlocksPoster = Callable[[str, str, list[dict[str, Any]]], "str | None"]

WINDOW_SEC = 600.0


@dataclass(frozen=True)
class GroupedMessage:
    """What a group posts: the opening text and the recurrence text for a
    count. With `blocks` the poster is a BlocksPoster and gets the payload as
    a third argument; the recurrence uses `recurrence_blocks` when given."""

    text: str
    recurrence_text: Callable[[int], str]
    blocks: list[dict[str, Any]] | None = None
    recurrence_blocks: Callable[[int], list[dict[str, Any]]] | None = None


def prune_groups(groups: dict[str, dict[str, Any]], now: float, window: float) -> None:
    for key in [k for k, v in groups.items() if now - float(v.get("last_ts", 0.0)) > window]:
        del groups[key]


def post_grouped(
    groups: dict[str, dict[str, Any]],
    key: str,
    *,
    now: float,
    window: float,
    post: Poster | BlocksPoster,
    message: GroupedMessage,
    add: int = 1,
) -> None:
    """Opens a message for a new key, or threads a recurrence under the old one."""
    def send(thread_ts: str, body: str, payload: list[dict[str, Any]] | None) -> str | None:
        if payload is None:
            return cast("Poster", post)(thread_ts, body)
        return cast("BlocksPoster", post)(thread_ts, body, payload)

    entry = groups.get(key)
    if entry and now - float(entry.get("last_ts", 0.0)) <= window:
        entry["count"] = int(entry.get("count", 1)) + add
        entry["last_ts"] = now
        count = int(entry["count"])
        recurrence_blocks = message.recurrence_blocks
        send(
            str(entry.get("thread_ts", "")), message.recurrence_text(count),
            recurrence_blocks(count) if recurrence_blocks is not None else None,
        )
        return
    ts = send("", message.text, message.blocks)
    groups[key] = {"thread_ts": ts or "", "first_ts": now, "last_ts": now, "count": add}
