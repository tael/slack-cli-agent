"""Runs a stream-json engine and returns at its result event instead of at process exit.

The result event is the last thing a claude turn says, but the process
lingers after it (teardown, SessionEnd hooks). The caller gets the response at
the result event; the process is reaped here, under the same deadline timer as
before. The Stop hook runs before the result event, so its verdict is already
in the stream.
"""

from __future__ import annotations

import contextlib
import json
import logging
import signal
import subprocess
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .claude_result import background_tasks_pending
from .stream import (
    TERM_GRACE_SEC,
    StreamedProcess,
    _drain,
    _join_readers,
    _signal_group,
)

log = logging.getLogger(__name__)

#: Decides, from the stdout read so far, whether the result event just seen is
#: the turn's final answer and the caller may have it before the process exits.
SettledCheck = Callable[[str], bool]


class _LiveProcesses:
    """Processes returned to the caller before they exited; ended on worker shutdown."""

    def __init__(self) -> None:
        self._items: dict[int, subprocess.Popen[str]] = {}
        self._lock = threading.Lock()

    def add(self, process: subprocess.Popen[str]) -> None:
        with self._lock:
            self._items[process.pid] = process

    def discard(self, process: subprocess.Popen[str]) -> None:
        with self._lock:
            self._items.pop(process.pid, None)

    def count(self) -> int:
        with self._lock:
            return len(self._items)

    def terminate_all(self) -> None:
        with self._lock:
            items = list(self._items.values())
        for process in items:
            _signal_group(process, signal.SIGTERM)
        for process in items:
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=TERM_GRACE_SEC)
            _signal_group(process, signal.SIGKILL)


LIVE_PROCESSES = _LiveProcesses()


def terminate_live_stream_json() -> None:
    """For worker shutdown: ends every engine group that was handed back before it exited."""
    LIVE_PROCESSES.terminate_all()


@dataclass
class _ResultWatch:
    """Reads stdout lines as they arrive and says when the turn's result is final."""

    settled: SettledCheck
    ready: threading.Event
    progress: Callable[[str], None] | None = None

    def __post_init__(self) -> None:
        self._lines: list[str] = []
        self._tasks_pending = False

    def __call__(self, line: str) -> None:
        if self.progress is not None:
            with contextlib.suppress(Exception):
                self.progress(line)
        self._lines.append(line)
        event = _event_of(line)
        if event is None:
            return
        pending = background_tasks_pending(event)
        if pending is not None:
            self._tasks_pending = pending
            return
        if event.get("type") == "result" and not self._tasks_pending and self.settled("".join(self._lines)):
            self.ready.set()


def _event_of(line: str) -> Mapping[str, Any] | None:
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        event = json.loads(text)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, Mapping) else None


@dataclass
class StreamJsonTransport:
    settled: SettledCheck

    def run(
        self, cmd: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None,
        on_stdout_line: Callable[[str], None] | None = None,
    ) -> StreamedProcess:
        return run_until_result(cmd, cwd, timeout, env, self.settled, on_stdout_line)


def run_until_result(
    cmd: list[str],
    cwd: str,
    timeout: float,
    env: Mapping[str, str] | None,
    settled: SettledCheck,
    on_stdout_line: Callable[[str], None] | None = None,
) -> StreamedProcess:
    """run_streaming() that returns at the first final result event.

    A process that exits first is handled as run_streaming does, including the
    deadline. After an early return the deadline timer stays armed and ends the
    process group at expiry instead of raising.
    """
    process = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=dict(env) if env is not None else None,
        start_new_session=True,
    )
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    result_ready = threading.Event()
    watch = _ResultWatch(settled, result_ready, on_stdout_line)
    readers = [
        threading.Thread(target=_drain, args=(process.stdout, out_chunks, watch), daemon=True),
        threading.Thread(target=_drain, args=(process.stderr, err_chunks, None), daemon=True),
    ]
    for reader in readers:
        reader.start()
    state = _Deadline(process, timeout)
    state.start()
    exited = threading.Event()
    waiter = threading.Thread(target=_wait_exit, args=(process, exited), daemon=True)
    waiter.start()
    while not (exited.is_set() or result_ready.is_set()):
        exited.wait(0.02)
        if result_ready.is_set():
            break
    if exited.is_set():
        return _finish_exited(cmd, process, readers, state, out_chunks, err_chunks, timeout)
    if not state.detach():
        return _finish_exited(cmd, process, readers, state, out_chunks, err_chunks, timeout)
    LIVE_PROCESSES.add(process)
    threading.Thread(
        target=_reap, args=(process, readers, state, exited), daemon=True, name="stream-json-reaper",
    ).start()
    return StreamedProcess(
        cmd, 0, "".join(list(out_chunks)), "".join(list(err_chunks)), output_truncated=False,
    )


def _wait_exit(process: subprocess.Popen[str], exited: threading.Event) -> None:
    process.wait()
    exited.set()


class _Deadline:
    """The request deadline: ends the engine group, and raises in the caller only until detach()."""

    def __init__(self, process: subprocess.Popen[str], timeout: float) -> None:
        self._process = process
        self._timeout = timeout
        self._lock = threading.Lock()
        self._detached = False
        self.expired = threading.Event()
        self.exited = threading.Event()
        self._timer = threading.Timer(timeout, self._on_deadline)
        self._timer.daemon = True

    def start(self) -> None:
        self._timer.start()

    def detach(self) -> bool:
        """False when the deadline already fired: the caller is on the timeout path."""
        with self._lock:
            if self.expired.is_set():
                return False
            self._detached = True
            return True

    def cancel(self) -> None:
        self.exited.set()
        self._timer.cancel()

    def join_if_expired(self) -> None:
        if self.expired.is_set():
            self._timer.join()

    def _on_deadline(self) -> None:
        with self._lock:
            detached = self._detached
            if not detached:
                self.expired.set()
        pid = self._process.pid
        log.warning("제한 %.0f초를 넘겨 엔진 프로세스 그룹에 종료를 요청한다 : pid=%d", self._timeout, pid)
        _signal_group(self._process, signal.SIGTERM)
        if not self.exited.wait(TERM_GRACE_SEC):
            log.warning("종료 요청 뒤 %.0f초 안에 안 끝나 강제 종료한다 : pid=%d", TERM_GRACE_SEC, pid)
        _signal_group(self._process, signal.SIGKILL)


def _finish_exited(
    cmd: list[str], process: subprocess.Popen[str], readers: list[threading.Thread],
    state: _Deadline, out_chunks: list[str], err_chunks: list[str], timeout: float,
) -> StreamedProcess:
    returncode = process.wait()
    state.cancel()
    state.join_if_expired()
    truncated = not _join_readers(readers, process)
    if state.expired.is_set():
        raise subprocess.TimeoutExpired(
            cmd, timeout, output="".join(out_chunks), stderr="".join(err_chunks),
        )
    return StreamedProcess(
        cmd, returncode, "".join(out_chunks), "".join(err_chunks), output_truncated=truncated,
    )


def _reap(
    process: subprocess.Popen[str], readers: list[threading.Thread], state: _Deadline,
    exited: threading.Event,
) -> None:
    """Waits the process out so it leaves no zombie; the deadline timer is what ends a stuck one."""
    try:
        exited.wait()
        returncode = process.returncode
        state.cancel()
        _join_readers(readers, process)
        if returncode not in (0, None):
            log.warning("결과를 돌려준 뒤 엔진이 종료코드 %s 로 끝났다 : pid=%d", returncode, process.pid)
    finally:
        LIVE_PROCESSES.discard(process)
