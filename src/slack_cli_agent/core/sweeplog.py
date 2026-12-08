"""Record each sweep run, including runs that deleted nothing, so a quiet log can be told apart from a sweep that never
ran.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)


class SweepLog:

    def __init__(self, name: str) -> None:
        self._name = name
        self._idle_runs = 0
        self._total = 0

    def record(self, removed: int) -> None:
        self._total += removed
        if removed:
            self._idle_runs = 0
            log.info("%s 정리 %d건, 누적 %d건", self._name, removed, self._total)
            return
        self._idle_runs += 1
        log.info(
            "%s 정리 0건, 지울 것 없이 연속 %d회, 누적 %d건",
            self._name, self._idle_runs, self._total,
        )
