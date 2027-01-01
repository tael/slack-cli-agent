"""Slowest tools of a long turn, for the self-audit issue body.

Only tool names, seconds and counts leave this module — never tool input or
result text.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

SLOW_TURN_SEC = 300.0
TOP_TOOLS = 3


def worked_sec(row: Mapping[str, Any]) -> float:
    """Elapsed seconds of an audit row, less the time the machine was suspended.

    `elapsed` is wall clock, so a closed lid counts as model or tool time in it.
    """
    parts = row.get("time_breakdown")
    suspended = parts.get("wall_minus_mono_sec") if isinstance(parts, Mapping) else None
    return max(0.0, float(row.get("elapsed") or 0) - float(suspended or 0))


@dataclass(frozen=True)
class ToolTotal:
    name: str
    sec: float
    calls: int
    failures: int


def tool_totals(lines: Sequence[tuple[float, Mapping[str, Any]]]) -> list[ToolTotal]:
    """Per-tool total wait, calls and failures, slowest first.

    A call's time runs from its tool_use line to its tool_result line. Calls
    with no result are skipped, as their time is unknown.
    """
    open_calls: dict[str, tuple[str, float]] = {}
    sec: dict[str, float] = defaultdict(float)
    calls: dict[str, int] = defaultdict(int)
    failures: dict[str, int] = defaultdict(int)
    for ts, data in sorted(lines, key=lambda item: item[0]):
        message = data.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                open_calls[str(block.get("id") or "")] = (str(block.get("name") or "?"), ts)
            elif block.get("type") == "tool_result":
                started = open_calls.pop(str(block.get("tool_use_id") or ""), None)
                if started is None:
                    continue
                name, start_ts = started
                sec[name] += max(0.0, ts - start_ts)
                calls[name] += 1
                if block.get("is_error") is True:
                    failures[name] += 1
    totals = [ToolTotal(name, sec[name], calls[name], failures[name]) for name in calls]
    totals.sort(key=lambda total: (-total.sec, total.name))
    return totals


def format_tool_total(total: ToolTotal) -> str:
    detail = f"{total.calls}회"
    if total.failures:
        detail += f", 실패 {total.failures}회"
    return f"{total.name} {total.sec:.0f}s({detail})"


def slow_turn_observation(
    lines: Sequence[tuple[float, Mapping[str, Any]]],
    turn_sec: float,
    *,
    threshold: float = SLOW_TURN_SEC,
    top_n: int = TOP_TOOLS,
) -> str:
    """One observation line naming the top tools of a turn over the threshold.

    Empty when the turn is not over the threshold or no tool call was timed.
    """
    if turn_sec <= threshold:
        return ""
    totals = tool_totals(lines)[:top_n]
    if not totals:
        return ""
    return " / ".join(format_tool_total(total) for total in totals)
