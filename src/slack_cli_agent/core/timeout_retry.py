"""How long a new-session retry may run after the first attempt failed."""

from __future__ import annotations

from typing import Any

from ..engine.turn_cancel import turn_stopped

# A retry on a fresh session has to reload context, so it mostly rescues a hung or broken
# resume, not a long task. The first attempt plus the retry stay within this multiple of the limit.
RETRY_TOTAL_RATIO = 1.25
# Below this share of the limit a fresh session cannot finish anything, so the retry is skipped.
RETRY_MIN_RATIO = 0.1


def retry_budget(limit_sec: float, elapsed_sec: float) -> float | None:
    """Seconds the retry may run, or None when too little of the limit is left to be worth a retry."""
    left = min(limit_sec, limit_sec * RETRY_TOTAL_RATIO - elapsed_sec)
    return left if left >= limit_sec * RETRY_MIN_RATIO else None


class RetryPolicy:
    def __init__(self, limit_sec: float, sessions: Any) -> None:
        self._limit_sec = limit_sec
        self._sessions = sessions

    def budget(self, turn: Any, elapsed_sec: float, auto_resume: Any) -> float | None:
        """Seconds a new-session retry of the failed `turn` may run; None when it is not retried."""
        response = turn.response
        if turn_stopped() or response.ok:
            return None
        if not self._sessions.should_retry_with_new_session(response.failure_reason or ""):
            return None
        if auto_resume.lease_lost() or auto_resume.reserve_timeout_resume(turn):
            return None
        if auto_resume.lease_lost():  # the claim may have gone while the resume was being queued
            return None
        budget = retry_budget(self._limit_sec, max(elapsed_sec, response.elapsed or 0.0))
        if budget is not None:
            auto_resume.note_first_attempt(turn, elapsed_sec)
        return budget
