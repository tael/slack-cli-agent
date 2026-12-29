"""Expected duration shown on the progress card.

Pure functions plus one cached history reader. The clock is always passed
in, so nothing here reads the time itself.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..core.timezones import KST

log = logging.getLogger(__name__)

#: Fewer past requests than this say nothing reliable about a workflow.
MIN_SAMPLES = 5

BASE_SEC = 20.0
PER_STEP_SEC = 45.0
PER_CALL_SEC = 8.0
LOW_FACTOR = 0.7
HIGH_FACTOR = 1.5
#: Past this ratio between the two ends (the heuristic's own is about 2.1) a single "~N" would hide the spread.
RANGE_RATIO = 2.2
#: Total over elapsed time once a request outlasted nearly every past one.
OVERRUN_FACTOR = 1.5
#: A finish time closer than this would be over before anyone reads it.
MIN_REMAINING_SEC = 15
#: From here on a request is compared only with the past ones that ran at least as long.
SETTLED_SEC = 60


@dataclass(frozen=True)
class HistoryStats:
    median: float
    p75: float
    count: int
    #: Every past duration, ascending: what the rest of a long request is judged from.
    durations: tuple[float, ...] = ()


def _percentile(sorted_values: Sequence[float], fraction: float) -> float:
    index = min(len(sorted_values) - 1, max(0, math.ceil(fraction * len(sorted_values)) - 1))
    return sorted_values[index]


class EtaHistory:
    """Per-workflow elapsed statistics read from the audit log's request rows.

    Re-read only when the file's mtime changes, so a tick never re-parses a
    large file.
    """

    def __init__(self, audit_path: Path | None) -> None:
        self._path = audit_path
        self._mtime: float | None = None
        self._stats: dict[str, HistoryStats] = {}

    def stats_for(self, workflow_id: str) -> HistoryStats | None:
        if not workflow_id or self._path is None:
            return None
        self._refresh()
        stats = self._stats.get(workflow_id)
        return stats if stats is not None and stats.count >= MIN_SAMPLES else None

    def _refresh(self) -> None:
        assert self._path is not None
        try:
            mtime = self._path.stat().st_mtime
        except OSError:
            self._mtime, self._stats = None, {}
            return
        if mtime == self._mtime:
            return
        self._mtime = mtime
        self._stats = _read_stats(self._path)


def _read_stats(path: Path) -> dict[str, HistoryStats]:
    samples: dict[str, list[float]] = {}
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                # Cheap filter first: most rows are other kinds.
                if '"request"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("kind") != "request":
                    continue
                workflow, elapsed = row.get("route_workflow_id"), row.get("elapsed")
                if isinstance(workflow, str) and workflow and isinstance(elapsed, (int, float)) and elapsed > 0:
                    samples.setdefault(workflow, []).append(float(elapsed))
    except OSError as exc:
        log.debug("예상 시간 기록 읽기 실패 : %s, %s", path, exc)
        return {}
    stats: dict[str, HistoryStats] = {}
    for workflow, values in samples.items():
        values.sort()
        stats[workflow] = HistoryStats(_percentile(values, 0.5), _percentile(values, 0.75), len(values), tuple(values))
    return stats


def heuristic_range(step_total: int = 0, tool_calls: int = 0) -> tuple[float, float]:
    base = BASE_SEC + PER_STEP_SEC * max(step_total, 0) + PER_CALL_SEC * max(tool_calls, 0)
    return base * LOW_FACTOR, base * HIGH_FACTOR


def estimate_range(
    stats: HistoryStats | None, step_total: int = 0, tool_calls: int = 0,
) -> tuple[float, float]:
    """(low, high) seconds. Past records, when present, set the floor of both ends."""
    low, high = heuristic_range(step_total, tool_calls)
    if stats is None:
        return low, high
    low = max(stats.median, (stats.median + low) / 2)
    return low, max(stats.p75, high, low * HIGH_FACTOR)


def format_duration(seconds: float) -> str:
    seconds = max(seconds, 0.0)
    if seconds < 60:
        return f"{max(10, round(seconds / 10) * 10)}초"
    minutes = max(1, round(seconds / 60))
    return f"{minutes}분"


def format_elapsed(seconds: float) -> str:
    total = max(int(seconds), 0)
    minutes, secs = divmod(total, 60)
    return f"{minutes}분 {secs}초" if minutes else f"{secs}초"


def format_elapsed_line(seconds: float) -> str:
    return f"소요 {format_elapsed(seconds)}"


def expected_total(stats: HistoryStats | None, elapsed: float) -> float:
    """How long a request that already ran `elapsed` seconds is likely to take in all.

    The median of the past requests that ran at least this long. Without
    enough of them it is OVERRUN_FACTOR times the elapsed time.
    """
    longer = [d for d in stats.durations if d > elapsed] if stats is not None else []
    if len(longer) >= MIN_SAMPLES:
        return max(_percentile(longer, 0.5), elapsed + MIN_REMAINING_SEC)
    return max(elapsed * OVERRUN_FACTOR, elapsed + MIN_REMAINING_SEC)


def _clock(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, KST).strftime("%H:%M")


def _span(low: float, high: float) -> str:
    if high <= low * RANGE_RATIO:
        return f"~{format_duration((low + high) / 2)}"
    left, right = format_duration(low), format_duration(high)
    if left == right:
        return f"~{right}"
    # Collapse the repeated unit when both ends share it (e.g. "1~3m" style).
    if left.endswith("분") and right.endswith("분"):
        return f"{left.removesuffix('분')}~{right}"
    if left.endswith("초") and right.endswith("초"):
        return f"{left.removesuffix('초')}~{right}"
    return f"{left}~{right}"


@dataclass(frozen=True)
class EtaProgress:
    """What the running request has shown so far."""

    step_total: int = 0
    step_done: int = 0
    tool_calls: int = 0


@dataclass(frozen=True)
class Eta:
    text: str
    #: Expected finish as an epoch time.
    finish: float


def eta_now(
    *,
    started_at: float,
    now: float,
    workflow_id: str = "",
    history: EtaHistory | None = None,
    progress: EtaProgress | None = None,
) -> Eta:
    """The card's ETA line for a request started at `started_at`. It always names a finish time.

    Once the elapsed time passes the estimate, the remaining steps are
    re-estimated from the measured pace per finished step, or without both a
    finished step and a known total, from the past requests that ran this long.
    """
    elapsed = max(now - started_at, 0.0)
    progress = progress or EtaProgress()
    step_total, step_done = progress.step_total, progress.step_done
    stats = history.stats_for(workflow_id) if history is not None else None
    # Judged without tool calls: they arrive about as fast as the budget they
    # add, which would keep the ceiling ahead of the clock forever.
    _, ceiling = estimate_range(stats, step_total, 0)
    if elapsed > ceiling:
        if step_done > 0 and step_total > step_done:
            remaining_steps = step_total - step_done
            remaining = remaining_steps * elapsed / step_done
            finish = now + remaining
            return Eta(
                f"예상 초과 · 남은 {remaining_steps}단계 기준 ~{format_duration(remaining)}"
                f" · 완료 예정 {_clock(finish)}", finish)
        total = expected_total(stats, elapsed)
        finish = started_at + total
        return Eta(f"예상 초과 · 총 ~{format_duration(total)} · 완료 예정 {_clock(finish)}", finish)
    low, high = estimate_range(stats, step_total, progress.tool_calls)
    if stats is not None and stats.durations and elapsed >= SETTLED_SEC:
        # Short requests are over by now, so the plain median no longer describes this one.
        low = high = expected_total(stats, elapsed)
    finish = started_at + max((low + high) / 2, elapsed + MIN_REMAINING_SEC)
    return Eta(f"예상 {_span(low, high)} · 완료 예정 {_clock(finish)}", finish)
