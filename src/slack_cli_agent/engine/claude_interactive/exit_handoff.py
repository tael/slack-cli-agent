"""Background /exit of a finished interactive turn, and the gate a resumed turn waits on.

Once a turn's answer is decided the process only has to shut down, and its
SessionEnd hooks (trace upload) can take seconds. The turn result is returned
first; this module finishes the process off the request path and lets the next
turn of the same session wait until the old process is really gone.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from slack_cli_agent.engine.claude_interactive.pty_driver import (
    LIVE_BACKENDS,
    TERMINATE_GRACE,
    Clock,
    PtyBackend,
)

log = logging.getLogger(__name__)

EXIT_WAIT_S = 10.0
POLL_S = 0.5
#: Gate poll tick while a previous process of the session is still exiting.
GATE_POLL_S = 0.05
#: Longest a new turn waits for the previous process: its /exit wait plus the terminate grace.
GATE_BUDGET_S = EXIT_WAIT_S + TERMINATE_GRACE
FORCE_GRACE_S = 0.5

ExitRunner = Callable[[Callable[[], None]], None]


def run_in_daemon_thread(job: Callable[[], None]) -> None:
    threading.Thread(target=job, name="interactive-exit", daemon=True).start()


@dataclass
class TurnOwnership:
    """A turn's scratch directory, and whether its process went to a background exit that now owns cleanup."""

    turn_dir: Path
    handed_off: bool = False


@dataclass
class _Pending:
    backend: PtyBackend
    done: threading.Event = field(default_factory=threading.Event)


class PendingExits:
    """Sessions whose previous process has not finished exiting."""

    def __init__(self) -> None:
        self._items: dict[str, _Pending] = {}
        self._lock = threading.Lock()

    def begin(self, session_id: str, backend: PtyBackend) -> _Pending:
        pending = _Pending(backend)
        with self._lock:
            self._items[session_id] = pending
        return pending

    def finish(self, session_id: str, pending: _Pending) -> None:
        with self._lock:
            if self._items.get(session_id) is pending:
                del self._items[session_id]
        pending.done.set()

    def is_pending(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._items

    def wait(self, session_id: str, clock: Clock, budget_s: float = GATE_BUDGET_S) -> bool:
        """Blocks until the session's previous process is gone; kills it when the budget runs out.

        Returns False when it had to be killed.
        """
        with self._lock:
            pending = self._items.get(session_id)
        if pending is None:
            return True
        until = clock.now() + budget_s
        while not pending.done.is_set() and clock.now() < until:
            clock.sleep(GATE_POLL_S)
        if pending.done.is_set():
            return True
        log.warning("이전 프로세스가 종료되지 않아 강제로 끝낸다(session=%s)", session_id)
        pending.backend.terminate(grace=FORCE_GRACE_S)
        return False


PENDING_EXITS = PendingExits()


@dataclass(frozen=True)
class ExitScheduler:
    clock: Clock
    pending_exits: PendingExits
    runner: ExitRunner

    def start(self, backend: PtyBackend, session_id: str, on_released: Callable[[], None]) -> None:
        """Sends /exit from the runner, waits for the process, terminates leftovers, then releases the session.

        The backend stays in LIVE_BACKENDS until it is gone, so worker shutdown still reaps it.
        """
        clock = self.clock
        pending = self.pending_exits.begin(session_id, backend)

        def job() -> None:
            begun = clock.now()
            try:
                if backend.poll() is None:
                    backend.send_exit()
                    until = begun + EXIT_WAIT_S
                    while backend.poll() is None and clock.now() < until:
                        backend.read(min(POLL_S, max(until - clock.now(), 0.0)))
                exited = clock.now()
                backend.terminate(grace=TERMINATE_GRACE)
                log.info(
                    "백그라운드 종료 끝(session=%s, exit_wait=%.2fs, terminate=%.2fs)",
                    session_id, exited - begun, clock.now() - exited,
                )
            finally:
                try:
                    backend.terminate(grace=FORCE_GRACE_S)
                finally:
                    LIVE_BACKENDS.discard(backend)
                    self.pending_exits.finish(session_id, pending)
                    on_released()

        self.runner(job)
