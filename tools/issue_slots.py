"""The daemon loop: claims while a slot is free and runs each claimed unit on its own thread."""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass

from issue_ports import Config, Ports, Unit

log = logging.getLogger("issue_manager")


@dataclass(frozen=True)
class Daemon:
    """What the loop needs of the manager. `next_unit` is only ever called from the loop's own thread."""

    config: Config
    ports: Ports
    stopping: Callable[[], bool]
    next_unit: Callable[[], tuple[Unit | None, float]]
    run_unit: Callable[[Unit], float]
    backoff: Callable[[], float]
    stamp: Callable[[], None]
    put_off: Callable[[], bool]


class Slots:
    """The runs in flight, and the rest each ended one asks for."""

    def __init__(self, daemon: Daemon) -> None:
        self.daemon = daemon
        self._threads: set[threading.Thread] = set()
        self._ended: queue.Queue[tuple[threading.Thread, float]] = queue.Queue()

    @property
    def busy(self) -> bool:
        return bool(self._threads)

    @property
    def free(self) -> bool:
        return len(self._threads) < self.daemon.config.runs

    def start(self, unit: Unit) -> None:
        thread = threading.Thread(target=self._run, args=(unit,), name=f"issue-{unit.number}")
        thread.start()
        self._threads.add(thread)

    def _run(self, unit: Unit) -> None:
        try:
            delay = self.daemon.run_unit(unit)
        except Exception:
            log.exception("이슈 #%s 실행 실패", unit.number)
            delay = self.daemon.backoff()
        self._ended.put((threading.current_thread(), delay))

    def ended(self, timeout: float = 0) -> list[float]:
        """The rests asked for by runs that ended, waiting up to `timeout` real seconds for the first."""
        delays: list[float] = []
        while self._threads:
            try:
                thread, delay = self._ended.get(block=bool(timeout) and not delays, timeout=timeout or None)
            except queue.Empty:
                break
            thread.join()
            self._threads.discard(thread)
            delays.append(delay)
        return delays

    def join(self) -> None:
        for thread in self._threads:
            thread.join()


def serve(daemon: Daemon) -> int:
    """Loops until stopped, or until the checkout moved and every run ended, so the supervisor starts the new code."""
    ports = daemon.ports
    slots = Slots(daemon)
    started_at = ports.head()
    log.info("동시 실행 %d건", daemon.config.runs)
    moved = False
    # No claim before these. An ended run clears `idle`, the rest after finding nothing, and never shortens `held`.
    held = idle = 0.0
    try:
        while not daemon.stopping() and not (moved and not slots.busy):
            try:
                if not moved and slots.free and ports.clock() >= max(held, idle):
                    if ports.head() != started_at:
                        moved = True
                        log.info("체크아웃이 바뀌었다. 실행 중인 것이 끝나면 새 코드로 뜨도록 끝낸다")
                        continue
                    unit, rest = daemon.next_unit()
                    if unit is not None:
                        slots.start(unit)
                        continue
                    if daemon.put_off():
                        held = max(held, ports.clock() + rest)
                    else:
                        idle = ports.clock() + rest
            except Exception:
                log.exception("회차 실패")
                held = ports.clock() + daemon.backoff()
            if delays := _wait(daemon, slots, moved=moved, until=max(held, idle)):
                held, idle = max(held, ports.clock() + max(delays)), 0.0
    finally:
        slots.join()
    return 0


def _wait(daemon: Daemon, slots: Slots, *, moved: bool, until: float) -> list[float]:
    """One slice of waiting, short since a signal does not cut a sleep short."""
    if not slots.free:
        return slots.ended(timeout=1.0)
    # The heartbeat is written only while a slot is open.
    daemon.stamp()
    if moved:
        return slots.ended(timeout=1.0)
    daemon.ports.sleep(max(min(1.0, until - daemon.ports.clock()), 0.0))
    return slots.ended()
