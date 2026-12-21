"""What this process sent to engine process groups, kept to name who ended an engine.

An engine that exits 143 was sent SIGTERM by someone. When the ledger holds no
SIGTERM for its pid, no code in this process sent one, so it came from outside.
"""

from __future__ import annotations

import signal
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

SOURCE_DEADLINE = "deadline"
SOURCE_TURN_STOP = "turn_stop"
SOURCE_CANCELLED = "cancelled"
SOURCE_SHUTDOWN = "shutdown"
SOURCE_START_ABORTED = "start_aborted"
SOURCE_DRAIN_CLEANUP = "drain_cleanup"
SOURCE_SILENCE_WATCHDOG = "silence_watchdog"

#: Exit codes a SIGTERM leaves: the shell convention 128+15 (an engine that handled the signal) and
#: the negative signal number (a process the signal ended directly).
SIGTERM_EXIT_CODES = frozenset({128 + signal.SIGTERM, -signal.SIGTERM})

LEDGER_LIMIT = 256


@dataclass(frozen=True)
class SentSignal:
    pid: int
    sig: int
    source: str
    at: float


class SignalLedger:
    def __init__(self, limit: int = LEDGER_LIMIT, clock: Callable[[], float] = time.monotonic) -> None:
        self._items: deque[SentSignal] = deque(maxlen=limit)
        self._lock = threading.Lock()
        self._clock = clock

    def note(self, pid: int, sig: int, source: str) -> None:
        with self._lock:
            self._items.append(SentSignal(pid, sig, source, self._clock()))

    def last_term(self, pid: int) -> SentSignal | None:
        with self._lock:
            for item in reversed(self._items):
                if item.pid == pid and item.sig == signal.SIGTERM:
                    return item
        return None

    def now(self) -> float:
        return self._clock()


LEDGER = SignalLedger()


def exit_cause(pid: int | None, returncode: int, ledger: SignalLedger = LEDGER) -> str:
    """Who ended an engine that exited by SIGTERM, for the log line; "" for any other exit."""
    if returncode not in SIGTERM_EXIT_CODES:
        return ""
    sent = ledger.last_term(pid) if pid is not None else None
    if sent is None:
        return "종료 주체=외부 (이 프로세스가 보낸 SIGTERM 기록이 없다)"
    return f"종료 주체=이 프로세스의 {sent.source} ({ledger.now() - sent.at:.1f}초 전 SIGTERM 전송)"
