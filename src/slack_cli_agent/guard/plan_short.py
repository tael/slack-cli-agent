"""Turns whose message only calls or greets the bot get a short plan without the planner."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

#: Set by the pipeline to "1" on a turn whose message only calls or greets the bot.
SHORT_CALL_ENV = "SCA_PLAN_SHORT_CALL"
GREETINGS = ("안녕", "안녕하세요", "하이", "hi", "hello")
_MENTION = re.compile(r"<[@!][^>]*>")


def _bare(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


def is_call_only(text: str, call_names: Any) -> bool:
    """The whole message, without mentions, spaces and punctuation, is a call name or a greeting."""
    body = _bare(_MENTION.sub("", text))
    return bool(body) and body in {_bare(word) for word in (*call_names, *GREETINGS)}


def short_call(env: Mapping[str, str] | None = None) -> bool:
    return (env if env is not None else os.environ).get(SHORT_CALL_ENV) == "1"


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
