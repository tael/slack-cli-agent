"""Background /exit of a finished interactive turn, and the gate a resumed turn waits on.

Once a turn's answer is decided the process only has to shut down, and its
SessionEnd hooks (trace upload) can take seconds. The turn result is returned
first; this module finishes the process off the request path and lets the next
turn of the same session wait until the old process is really gone.
"""

from __future__ import annotations

import dataclasses
import logging
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from slack_cli_agent.core.audit_execution_path import SESSION_GATE_KEY
from slack_cli_agent.engine.claude_interactive.argv import InteractiveArgvError, session_id_of
from slack_cli_agent.engine.claude_interactive.pty_driver import (
    LIVE_BACKENDS,
    TERMINATE_GRACE,
    Clock,
    PtyBackend,
    SystemClock,
)

if TYPE_CHECKING:
    from slack_cli_agent.engine.base import EngineResponse

log = logging.getLogger(__name__)

EXIT_WAIT_S = 10.0
POLL_S = 0.5
#: Gate poll tick while a previous process of the session is still exiting.
GATE_POLL_S = 0.05
#: Longest a new turn waits for the previous process: its /exit wait plus the terminate grace.
GATE_BUDGET_S = EXIT_WAIT_S + TERMINATE_GRACE
FORCE_GRACE_S = 0.5

ExitRunner = Callable[[Callable[[], None]], None]
CostBackfillSink = Callable[..., None]


@dataclass
class CostBackfill:
    """Where a cost table found after the reply went out is recorded; unset means it is dropped."""

    sink: CostBackfillSink | None = None

    def record(self, **fields: Any) -> None:
        if self.sink is None:
            return
        try:
            self.sink(**fields)
        except (OSError, sqlite3.Error):
            log.warning("비용 후속 기록 실패(session=%s)", fields.get("session_id"), exc_info=True)


COST_BACKFILL = CostBackfill()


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


    def wait_all(self, clock: Clock, budget_s: float = GATE_BUDGET_S) -> bool:
        """Waits until no process is exiting; False when the budget ran out first."""
        until = clock.now() + budget_s
        while self._any() and clock.now() < until:
            clock.sleep(GATE_POLL_S)
        return not self._any()

    def _any(self) -> bool:
        with self._lock:
            return bool(self._items)


PENDING_EXITS = PendingExits()


def drain_pending_exits() -> bool:
    """For worker shutdown: lets background exits finish their SessionEnd hooks before groups are killed."""
    return PENDING_EXITS.wait_all(SystemClock())


def wait_for_session_exit(
    cmd: list[str], timeout: float = GATE_BUDGET_S, pending_exits: PendingExits = PENDING_EXITS,
    clock: Clock | None = None,
) -> float:
    """Seconds spent waiting for the previous process of the session in `cmd`; 0 when none or no session id."""
    try:
        session_id = session_id_of(cmd)
    except InteractiveArgvError:
        return 0.0
    clock = clock or SystemClock()
    begun = clock.now()
    pending_exits.wait(session_id, clock, min(GATE_BUDGET_S, max(timeout, 0.0)))
    return clock.now() - begun


@dataclass
class SessionGate:
    """What the gate in front of one engine spawn waited."""

    waited_sec: float = 0.0


def gate_on_session_exit(execute: Callable[..., Any]) -> tuple[Callable[..., Any], SessionGate]:
    """Wraps a spawn so every claude start with a session id waits for that session's previous exit.

    The wait comes out of the spawn's own timeout. The wrapper's SessionGate says how long it waited.
    """
    gate = SessionGate()

    def gated(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        timeout = kwargs.get("timeout")
        gate.waited_sec = wait_for_session_exit(cmd, GATE_BUDGET_S if timeout is None else timeout)
        if timeout is not None and gate.waited_sec > 0:
            kwargs["timeout"] = max(timeout - gate.waited_sec, 1.0)
        return execute(cmd, *args, **kwargs)

    return gated, gate


def with_session_gate(response: EngineResponse, gate: SessionGate) -> EngineResponse:
    """The response with the gate wait in raw, where the audit's time breakdown reads it."""
    if gate.waited_sec <= 0:
        return response
    return dataclasses.replace(response, raw={**response.raw, SESSION_GATE_KEY: round(gate.waited_sec, 3)})


@dataclass(frozen=True)
class ExitScheduler:
    clock: Clock
    pending_exits: PendingExits
    runner: ExitRunner

    def start(
        self, backend: PtyBackend, session_id: str, on_released: Callable[[], None],
        after_exit: Callable[[], None] | None = None,
    ) -> bool:
        """Finishes a process whose /exit has been sent: waits for it, terminates leftovers, releases the session.

        The backend stays in LIVE_BACKENDS until it is gone, so worker shutdown still reaps it.
        `after_exit` runs once the exit wait is over, before the leftovers are terminated.
        Returns False when the runner could not start, in which case the exit ran here instead.
        """
        clock = self.clock
        pending = self.pending_exits.begin(session_id, backend)

        def job() -> None:
            begun = clock.now()
            try:
                until = begun + EXIT_WAIT_S
                while backend.poll() is None and clock.now() < until:
                    backend.read(min(POLL_S, max(until - clock.now(), 0.0)))
                exited = clock.now()
                if after_exit is not None:
                    after_exit()
                backend.terminate(grace=TERMINATE_GRACE)
                log.info(
                    "백그라운드 종료 끝(session=%s, exit_wait=%.2fs, terminate=%.2fs)",
                    session_id, exited - begun, clock.now() - exited,
                )
            except OSError:
                log.exception("백그라운드 종료 중 오류(session=%s)", session_id)
                raise
            finally:
                try:
                    backend.terminate(grace=FORCE_GRACE_S)
                finally:
                    LIVE_BACKENDS.discard(backend)
                    self.pending_exits.finish(session_id, pending)
                    on_released()

        try:
            self.runner(job)
        except RuntimeError:
            log.warning("종료 스레드를 시작하지 못해 직접 기다린다(session=%s)", session_id, exc_info=True)
            job()
            return False
        return True
