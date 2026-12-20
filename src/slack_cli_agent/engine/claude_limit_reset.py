"""When a Claude usage-limit message says the limit lifts.

The CLI words it as "... limit · resets 3pm (Zone/Name)": a wall-clock time
with an optional IANA zone. Anything else gives no reset time and the caller
falls back to a bounded default.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..core.timezones import KST

_RESET_RE = re.compile(
    r"resets\s+(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>am|pm)"
    r"(?:\s*\((?P<zone>[A-Za-z_]+(?:/[A-Za-z_+\-0-9]+)*)\))?",
    re.IGNORECASE,
)

#: A wall-clock reset is never more than a day ahead; anything longer is a bug.
MAX_COOLDOWN_SEC = 86400.0


def _zone(name: str | None) -> tzinfo:
    if not name:
        return KST
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return KST


def reset_epoch(detail: str, now: float) -> float | None:
    """Epoch seconds of the next reset the message names, after `now`; None when it names none."""
    match = _RESET_RE.search(detail)
    if match is None:
        return None
    hour = int(match["hour"])
    if not 1 <= hour <= 12:
        return None
    minute = int(match["minute"] or 0)
    if minute > 59:
        return None
    hour = hour % 12 + (12 if match["meridiem"].lower() == "pm" else 0)
    zone = _zone(match["zone"])
    local_now = datetime.fromtimestamp(now, zone)
    target = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target.timestamp() <= now:
        target += timedelta(days=1)
    return target.timestamp()
