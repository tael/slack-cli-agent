"""Repeat-denial notice shared by every PreToolUse guard.

A guard that keeps refusing the same turn gets retried by the engine until the
turn budget is gone. The guard log already records each denial, so the runner
reads its bounded tail and prefixes the next denial of that guard and turn.
The main loop and each worker count apart: the notice tells its reader to stop,
and a worker has not seen the denials another one received.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from slack_cli_agent.core.jsonl import jsonl_lines

TURN_ENV = "TURN_ID"
REPEAT_AFTER = 2
LOG_TAIL_BYTES = 65_536

REPEAT_PREFIX = (
    "[같은 가드가 이 턴에서 {count}번 거부했다. 같은 호출을 다시 시도하지 말고 "
    "이 가드를 더 부르지 마라. 답변으로 마무리하라.]\n"
)


def turn_of(env: Mapping[str, str]) -> str:
    return env.get(TURN_ENV, "").strip()


def _same_turn(
    record: Mapping[str, Any], session: object, guard: str, turn: str, agent: str
) -> bool:
    return (
        record.get("decision") == "deny"
        and record.get("guard") == guard
        and record.get("session") == session
        and (record.get("turn") or "") == turn
        and (record.get("agent") or "") == agent
    )


def _tail_records(path: Path) -> list[dict[str, Any]]:
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - LOG_TAIL_BYTES))
            raw = handle.read()
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    for line in jsonl_lines(raw.decode("utf-8", "ignore")):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def prior_denials(
    path: Path | None, session: object, guard: str, turn: str, agent: str = ""
) -> int:
    if path is None or not session:
        return 0
    return sum(1 for r in _tail_records(path) if _same_turn(r, session, guard, turn, agent))


def agent_of(data: Mapping[str, Any]) -> str:
    """The worker id of a hook payload, empty for the main loop."""
    return str(data.get("agent_id") or "")


def with_repeat_notice(reason: str, prior: int) -> str:
    if prior < REPEAT_AFTER:
        return reason
    return REPEAT_PREFIX.format(count=prior) + reason
