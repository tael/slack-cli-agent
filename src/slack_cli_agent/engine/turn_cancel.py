"""A way to end one turn's engine processes from another thread.

The worker opens a `TurnCancel` around each turn it handles. Every place that
spawns an engine process for the turn registers a kill callback with the token
of the thread it runs on, so a user stop reaches that turn's processes and no
other turn's. A process registered after the token was cancelled is killed at
once, which covers a stop that lands between the claim and the spawn.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import threading
from collections.abc import Callable, Iterator

log = logging.getLogger(__name__)


class TurnCancel:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._kills: list[Callable[[], None]] = []

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def cancel(self) -> None:
        """Marks the turn stopped and runs every registered kill once."""
        with self._lock:
            self._cancelled = True
            kills, self._kills = self._kills, []
        for kill in kills:
            self._run(kill)

    def register(self, kill: Callable[[], None]) -> Callable[[], None]:
        """Runs `kill` on cancel, or now when already cancelled. Returns the call that withdraws it."""
        with self._lock:
            late = self._cancelled
            if not late:
                self._kills.append(kill)
        if late:
            self._run(kill)

        def withdraw() -> None:
            with self._lock, contextlib.suppress(ValueError):
                self._kills.remove(kill)

        return withdraw

    @staticmethod
    def _run(kill: Callable[[], None]) -> None:
        try:
            kill()
        except OSError:
            log.warning("중단 요청에 엔진 프로세스를 종료하지 못했다", exc_info=True)


_current: contextvars.ContextVar[TurnCancel | None] = contextvars.ContextVar("turn_cancel", default=None)


@contextlib.contextmanager
def holding_cancel(cancel: TurnCancel) -> Iterator[None]:
    token = _current.set(cancel)
    try:
        yield
    finally:
        _current.reset(token)


def turn_stopped() -> bool:
    """Whether the turn running on this thread was stopped by the user."""
    cancel = _current.get()
    return cancel is not None and cancel.cancelled


def register_kill(kill: Callable[[], None]) -> Callable[[], None]:
    """Hooks `kill` to the current turn's cancel; a no-op withdraw when no turn is open on this thread."""
    cancel = _current.get()
    if cancel is None:
        return _nothing
    return cancel.register(kill)


def _nothing() -> None:
    return None
