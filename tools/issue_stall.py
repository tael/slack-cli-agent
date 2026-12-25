"""How the issue manager takes on a stalled issue: how often to try and what the run is told."""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

import issue_followup as followup

MARK = "<!-- sca-stall: "


def _key(reason: str) -> str:
    return hashlib.sha256(reason.encode("utf-8")).hexdigest()[:12]


def comment(sid: str, reason: str) -> str:
    return f"{MARK}{sid} {_key(reason)} -->\n정지를 해소하려고 맡았다: {reason}"


def due(comments: list[dict[str, Any]], reason: str, now: float) -> bool:
    """The same reason is tried again only after a wait that doubles each time, up to a day."""
    tail = f" {_key(reason)} -->"
    tried = [c for c in comments if (c["body"] or "").startswith(MARK) and c["body"].split("\n", 1)[0].endswith(tail)]
    if not tried:
        return True
    wait = min(followup.BACKOFF_BASE_SEC * 2 ** (len(tried) - 1), followup.BACKOFF_MAX_SEC)
    return now >= datetime.fromisoformat(tried[-1]["created_at"]).timestamp() + wait


def note(why: str) -> str:
    """The section added to the issue file of a run that was started for a stall."""
    return (
        f"## 정지 해소\n\n이 이슈는 정지로 판정돼 맡았다. {why}\n"
        "연결 PR, 원격 브랜치, 마지막 댓글, claim 상태를 조사해 막힌 원인을 풀고 이어서 처리한다. "
        "성공 기준을 이미 충족했거나 더 할 필요가 없으면 근거를 남기고 종결한다."
    )
