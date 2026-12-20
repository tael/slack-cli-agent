"""Named stage marks for one request, written to the audit row as stage_sec.

request_timing splits the engine run; this covers the handler's own work
before the engine starts and between the engine's return and the post, which
time_breakdown books as one pre_engine item and one other item. Each mark
closes the stage since the previous mark, so the stages add up to the span
from the first mark's origin to the last mark with no residue.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


class StageMarks:
    """Records the monotonic time each named stage ended.

    A name already marked keeps its first value: a retry on a fresh session
    runs the same stages again and must not rewrite the first attempt.
    """

    def __init__(self, clock: Callable[[], float] | None = None, origin: float = 0.0) -> None:
        self._clock = clock
        self._last = origin
        self._stages: dict[str, float] = {}

    @property
    def enabled(self) -> bool:
        return self._clock is not None

    def mark(self, name: str) -> None:
        if self._clock is None or name in self._stages:
            return
        now = self._clock()
        self._stages[name] = max(0.0, now - self._last)
        self._last = now

    def after(self, name: str) -> float:
        """Seconds of the stages marked after `name`; 0 when `name` was never marked."""
        names = list(self._stages)
        if name not in names:
            return 0.0
        return sum(self._stages[later] for later in names[names.index(name) + 1:])

    def as_audit_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {name: round(sec, 3) for name, sec in self._stages.items()}
        out["total_sec"] = round(sum(self._stages.values()), 3)
        return out


__all__ = ["StageMarks"]
