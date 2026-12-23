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
from .isolation import launch_form
from .run_timing import RunTiming
from .signal_ledger import (
    SOURCE_CANCELLED,
    SOURCE_DEADLINE,
    SOURCE_SHUTDOWN,
    SOURCE_START_ABORTED,
)
from .stream import (
    TERM_GRACE_SEC,
    StreamedProcess,
    _drain,
    _join_readers,
    _signal_group,
    stop_group,
)
from .turn_cancel import register_kill

log = logging.getLogger(__name__)


class EngineSilent(Exception):
    """A run that was handed its prompt gave no output within the limit the caller set."""

    def __init__(self, pid: int, limit: float) -> None:
        super().__init__(f"엔진이 프롬프트를 받은 뒤 {limit:.0f}초 동안 출력이 없다 : pid={pid}")
        self.pid = pid
        self.limit = limit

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
            _signal_group(process, signal.SIGTERM, SOURCE_SHUTDOWN)
        for process in items:
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=TERM_GRACE_SEC)
            _signal_group(process, signal.SIGKILL, SOURCE_SHUTDOWN)


LIVE_PROCESSES = _LiveProcesses()


def terminate_live_stream_json() -> None:
    """For worker shutdown: ends every engine group that was handed back before it exited."""
    LIVE_PROCESSES.terminate_all()


@dataclass
class _ResultWatch:
    """Reads stdout lines as they arrive and says when the turn's result is final.

    `on_result` runs at every result event with no background task pending:
    a process fed through stdin waits for more input after its result, so the
    pipe has to be closed for it to exit.
    """

    settled: SettledCheck
    ready: threading.Event
    progress: Callable[[str], None] | None = None
    on_result: Callable[[], None] | None = None
    timing: RunTiming | None = None

    def __post_init__(self) -> None:
        self._lines: list[str] = []
        self._tasks_pending = False

    def __call__(self, line: str) -> None:
        if self.progress is not None:
            with contextlib.suppress(Exception):
                self.progress(line)
        self._lines.append(line)
        event = _event_of(line)
        if self.timing is not None:
            self.timing.on_event(event)
        if event is None:
            return
        pending = background_tasks_pending(event)
        if pending is not None:
            self._tasks_pending = pending
            return
        if event.get("type") != "result" or self._tasks_pending:
            return
        if self.on_result is not None:
            with contextlib.suppress(Exception):
                self.on_result()
        if self.settled("".join(self._lines)):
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
    return StreamJsonRun(cmd, cwd, timeout, env, settled, on_stdout_line).result()


def user_message_line(prompt: str) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}, ensure_ascii=False)


class StreamJsonRun:
    """One engine process, started now; `result()` collects it.

    With `stdin_input` the process is started without its prompt and waits
    for `send()`; the deadline counts from the start either way.
    """

    def __init__(
        self,
        cmd: list[str],
        cwd: str,
        timeout: float,
        env: Mapping[str, str] | None,
        settled: SettledCheck,
        on_stdout_line: Callable[[str], None] | None = None,
        *,
        stdin_input: bool = False,
    ) -> None:
        self._cmd = cmd
        self._timeout = timeout
        argv, child_env = launch_form(cmd, env)
        self._process = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.PIPE if stdin_input else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=child_env,
            start_new_session=True,
        )
        LIVE_PROCESSES.add(self._process)
        self._timing = RunTiming()
        if not stdin_input:
            self._timing.mark_sent()
        self._state = _Deadline(self._process, timeout)
        self._out: list[str] = []
        self._err: list[str] = []
        self._result_ready = threading.Event()
        self._exited = threading.Event()
        self._readers: list[threading.Thread] = []
        self._withdraw_kill: Callable[[], None] = lambda: None
        try:
            self._start_watchers(settled, on_stdout_line)
        except BaseException:
            self._abort_start()
            raise
        self._withdraw_kill = register_kill(lambda: stop_group(self._process, self._exited))

    def _start_watchers(self, settled: SettledCheck, on_stdout_line: Callable[[str], None] | None) -> None:
        process = self._process
        watch = _ResultWatch(settled, self._result_ready, on_stdout_line, self.close_input, self._timing)
        self._readers = [
            threading.Thread(target=_drain, args=(process.stdout, self._out, watch), daemon=True),
            threading.Thread(target=_drain, args=(process.stderr, self._err, None), daemon=True),
        ]
        for reader in self._readers:
            reader.start()
        threading.Thread(target=_wait_exit, args=(process, self._exited), daemon=True).start()
        self._state.start()

    def _abort_start(self) -> None:
        """A start that failed after the spawn: the engine group must not outlive the half-built run."""
        process = self._process
        self._state.abandon()
        _signal_group(process, signal.SIGKILL, SOURCE_START_ABORTED)
        process.wait()
        self.close_input()
        self._release()

    @property
    def pid(self) -> int:
        return self._process.pid

    def alive(self) -> bool:
        return not self._exited.is_set()

    def send_prompt(self, prompt: str) -> None:
        self.send(user_message_line(prompt))

    def send(self, text: str) -> None:
        """Writes the prompt's stdin line; OSError when the process is already gone."""
        self.write_line(text)
        self._timing.mark_sent()

    def write_line(self, text: str) -> None:
        """Writes one stdin line that is not the prompt, so silence is not counted from it."""
        stdin = self._process.stdin
        if stdin is None:
            raise OSError("엔진 입력 파이프가 없다")
        stdin.write(text if text.endswith("\n") else text + "\n")
        stdin.flush()

    def close_input(self) -> None:
        stdin = self._process.stdin
        if stdin is not None:
            with contextlib.suppress(OSError, ValueError):
                stdin.close()

    def wait_output_end(self) -> None:
        """Blocks until the process has exited and its stdout was read to the end."""
        self._exited.wait()
        _join_readers(self._readers, self._process)

    def result(
        self, silence_limit: float | None = None, on_silent: Callable[[float], None] | None = None,
    ) -> StreamedProcess:
        """Waits for the result event or the exit. After `silence_limit` seconds with no output since the
        prompt, `on_silent` is called once and the wait goes on; without it EngineSilent is raised and the
        process is left running for the caller to end."""
        flagged = False
        while not (self._exited.is_set() or self._result_ready.is_set()):
            if silence_limit is not None and not flagged and self._timing.silent_for(silence_limit):
                if on_silent is None:
                    raise EngineSilent(self._process.pid, silence_limit)
                flagged = True
                self._timing.flag_silence()
                on_silent(silence_limit)
            self._exited.wait(0.02)
        if self._exited.is_set() or not self._state.detach():
            return self._finish_exited()
        threading.Thread(target=self._reap, daemon=True, name="stream-json-reaper").start()
        return StreamedProcess(
            self._cmd, 0, "".join(list(self._out)), "".join(list(self._err)), output_truncated=False,
        ).with_run(self._process.pid, self._timing.as_dict())

    def _release(self) -> None:
        LIVE_PROCESSES.discard(self._process)
        self._withdraw_kill()

    def cancel(self, source: str = SOURCE_CANCELLED) -> None:
        """Ends the process group now and reaps it; for a run nobody will collect. `source` names why."""
        self._state.abandon()
        _signal_group(self._process, signal.SIGTERM, source)
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._process.wait(timeout=TERM_GRACE_SEC)
        _signal_group(self._process, signal.SIGKILL, source)
        self._process.wait()
        self.close_input()
        _join_readers(self._readers, self._process)
        self._release()

    def _finish_exited(self) -> StreamedProcess:
        process = self._process
        returncode = process.wait()
        self.close_input()
        self._state.cancel()
        self._state.join_if_expired()
        truncated = not _join_readers(self._readers, process)
        self._release()
        if self._state.expired.is_set():
            raise subprocess.TimeoutExpired(
                self._cmd, self._timeout, output="".join(self._out), stderr="".join(self._err),
            )
        return StreamedProcess(
            self._cmd, returncode, "".join(self._out), "".join(self._err), output_truncated=truncated,
        ).with_run(process.pid, self._timing.as_dict())

    def _reap(self) -> None:
        """Waits the process out so it leaves no zombie; the deadline timer is what ends a stuck one."""
        process = self._process
        try:
            self._exited.wait()
            returncode = process.returncode
            self.close_input()
            self._state.cancel()
            _join_readers(self._readers, process)
            if returncode not in (0, None):
                log.warning("결과를 돌려준 뒤 엔진이 종료코드 %s 로 끝났다 : pid=%d", returncode, process.pid)
        finally:
            self._release()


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
        self._abandoned = False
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

    def abandon(self) -> None:
        """For a run the caller ends itself: the timer must not signal a group that is already gone."""
        with self._lock:
            self._abandoned = True
        self.cancel()

    def _signal_unless_abandoned(self, sig: int) -> None:
        with self._lock:
            if not self._abandoned:
                _signal_group(self._process, sig, SOURCE_DEADLINE)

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
        self._signal_unless_abandoned(signal.SIGTERM)
        if not self.exited.wait(TERM_GRACE_SEC):
            log.warning("종료 요청 뒤 %.0f초 안에 안 끝나 강제 종료한다 : pid=%d", TERM_GRACE_SEC, pid)
        self._signal_unless_abandoned(signal.SIGKILL)
