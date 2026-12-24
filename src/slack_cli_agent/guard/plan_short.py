"""The plan file of a turn that needs no planner."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from . import main_direct
from .short_call import short_call


def off(data: Mapping[str, Any], paths: Iterable[Callable[[str], Path]]) -> str:
    """The start result of a turn without the plan flow. A single-loop one also drops the earlier turn's plan:
    agent_cap would time this request from that plan's start."""
    transcript = data.get("transcript_path")
    if transcript and not data.get("agent_id") and main_direct.enabled():
        for path in paths:
            path(str(transcript)).unlink(missing_ok=True)
    return "off"


def begin(plan: Path, stale: Iterable[Path], write: Callable[[Path, dict[str, Any]], None]) -> bool:
    """Drop the previous turn's files; on a short call, record the plan and return True."""
    for path in (plan, *stale):
        path.unlink(missing_ok=True)
    plan.parent.mkdir(parents=True, exist_ok=True)
    if not short_call():
        return False
    now = time.time()
    write(plan, {"status": "ok", "type": "short", "branches": [], "started_at": now, "finished_at": now})
    return True
