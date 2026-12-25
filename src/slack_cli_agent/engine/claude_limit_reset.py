"""When a Claude usage-limit message says the limit lifts.

The CLI words it as "... limit · resets 3pm (Zone/Name)": a wall-clock time
with an optional IANA zone, preceded by "Jan 4," or "Jan 4 at" when the limit
is a weekly one, or written as 24-hour "13:00". Anything else gives no reset
time and the caller falls back to a bounded default.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..core.timezones import KST

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

_RESET_RE = re.compile(
    rf"resets\s+(?:(?P<month>{'|'.join(_MONTHS)})[a-z]*\s+(?P<day>\d{{1,2}})(?:,|\s+at)?\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?(?:\s*(?P<meridiem>am|pm))?"
    r"(?:\s*\((?P<zone>[A-Za-z_]+(?:/[A-Za-z_+\-0-9]+)*)\))?",
    re.IGNORECASE,
)

#: A dated reset further ahead than a weekly window is a misread.
_MAX_DATED_AHEAD = timedelta(days=8)

#: Keys of the raw "usage_limit" entry once every configured account is limited.
ALL_ACCOUNTS_KEY = "all_accounts"
RESET_KEY = "earliest_reset"

#: Longest an account or a caller is held back for one limit message.
MAX_COOLDOWN_SEC = 86400.0


def _zone(name: str | None) -> tzinfo:
    if not name:
        return KST
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return KST


def _clock_time(match: re.Match[str]) -> tuple[int, int] | None:
    """Hour and minute in 24-hour form; None when the digits are no time of day."""
    hour = int(match["hour"])
    minute = int(match["minute"] or 0)
    meridiem = (match["meridiem"] or "").lower()
    if minute > 59:
        return None
    if meridiem:
        return (hour % 12 + (12 if meridiem == "pm" else 0), minute) if 1 <= hour <= 12 else None
    # A bare number is no time; 24-hour form always carries the minutes.
    return (hour, minute) if match["minute"] and hour <= 23 else None


def reset_epoch(detail: str, now: float) -> float | None:
    """Epoch seconds of the next reset the message names, after `now`; None when it names none."""
    match = _RESET_RE.search(detail)
    if match is None:
        return None
    clock_time = _clock_time(match)
    if clock_time is None:
        return None
    hour, minute = clock_time
    local_now = datetime.fromtimestamp(now, _zone(match["zone"]))
    target = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if not match["month"]:
        if target.timestamp() <= now:
            target += timedelta(days=1)
        return target.timestamp()
    month = _MONTHS.index(match["month"].lower()) + 1
    try:
        target = target.replace(month=month, day=int(match["day"]))
        if target.timestamp() <= now:
            target = target.replace(year=target.year + 1)
    except ValueError:
        return None
    if target - local_now > _MAX_DATED_AHEAD:
        return None
    return target.timestamp()
