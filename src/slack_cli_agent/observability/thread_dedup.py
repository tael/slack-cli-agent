"""Window-based grouping shared by the admin-channel notifiers.

State is a mapping key -> {thread_ts, first_ts, last_ts, count}. The first
event of a key opens a new message; repeats inside the window are appended to
that message's thread.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

#: post(thread_ts, text) -> ts of the posted message; "" thread_ts is top-level.
#: Returns "" or None when the message only reached a place without threads.
Poster = Callable[[str, str], "str | None"]

WINDOW_SEC = 600.0


def prune_groups(groups: dict[str, dict[str, Any]], now: float, window: float) -> None:
    for key in [k for k, v in groups.items() if now - float(v.get("last_ts", 0.0)) > window]:
        del groups[key]


def post_grouped(
    groups: dict[str, dict[str, Any]],
    key: str,
    *,
    now: float,
    window: float,
    post: Poster,
    text: str,
    recurrence_text: Callable[[int], str],
    add: int = 1,
) -> None:
    """Opens a message for a new key, or threads a recurrence under the old one."""
    entry = groups.get(key)
    if entry and now - float(entry.get("last_ts", 0.0)) <= window:
        entry["count"] = int(entry.get("count", 1)) + add
        entry["last_ts"] = now
        post(str(entry.get("thread_ts", "")), recurrence_text(int(entry["count"])))
        return
    ts = post("", text)
    groups[key] = {"thread_ts": ts or "", "first_ts": now, "last_ts": now, "count": add}
