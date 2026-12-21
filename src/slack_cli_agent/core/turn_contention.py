"""Contention figures for one turn's audit row: how many turns ran beside it and how long it waited on locks.

A turn's scope is a contextvar, so a lock taken on the handler's own thread
books its wait to that turn without the lock knowing the turn. Outside a scope
(a prefetch thread, a test) the lock behaves as a plain one and books nothing.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from types import TracebackType
from typing import Any

#: Lock names as they appear in lock_wait_by_lock_sec; every name is always present.
SESSION_TURN_LOCK = "session_turn"
RETRIEVAL_LOCK = "retrieval"
LOCK_NAMES = (SESSION_TURN_LOCK, RETRIEVAL_LOCK)


class _TurnLedger:
    def __init__(self, concurrent_at_start: int, clock: Callable[[], float]) -> None:
        self.concurrent_at_start = concurrent_at_start
        self.clock = clock
        self.waits: dict[str, float] = dict.fromkeys(LOCK_NAMES, 0.0)

    def add(self, name: str, sec: float) -> None:
        self.waits[name] = self.waits.get(name, 0.0) + max(0.0, sec)


_current: ContextVar[_TurnLedger | None] = ContextVar("turn_ledger", default=None)


class InflightTurns:
    """Turns between scope entry and exit in this process."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._count = 0
        self._clock = clock

    @contextmanager
    def scope(self) -> Iterator[None]:
        """Counts the turn from here to exit; its ledger records how many others were already counted."""
        with self._lock:
            others = self._count
            self._count += 1
        token = _current.set(_TurnLedger(others, self._clock))
        try:
            yield
        finally:
            _current.reset(token)
            with self._lock:
                self._count -= 1


@contextmanager
def timed_acquire(name: str, lock: Any) -> Iterator[None]:
    """Holds `lock` for the body and books the time spent acquiring it to the current turn."""
    ledger = _current.get()
    started = ledger.clock() if ledger is not None else 0.0
    with lock:
        if ledger is not None:
            ledger.add(name, ledger.clock() - started)
        yield


class TimedLock:
    """A plain lock whose acquire wait is booked to the current turn under `name`."""

    def __init__(self, name: str) -> None:
        self._name = name
        self._lock = threading.Lock()

    def __enter__(self) -> None:
        ledger = _current.get()
        started = ledger.clock() if ledger is not None else 0.0
        self._lock.acquire()
        if ledger is not None:
            ledger.add(self._name, ledger.clock() - started)

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self._lock.release()


def turn_contention_fields() -> dict[str, Any]:
    """Request-row fields for the turn on this thread; empty outside a turn scope."""
    ledger = _current.get()
    if ledger is None:
        return {}
    return {
        "concurrent_turns_at_start": ledger.concurrent_at_start,
        "lock_wait_sec": round(sum(ledger.waits.values()), 3),
        "lock_wait_by_lock_sec": {name: round(sec, 3) for name, sec in ledger.waits.items()},
    }
