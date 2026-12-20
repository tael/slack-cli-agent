"""Pseudo-terminal process backend and the startup driver loop."""

from __future__ import annotations

import atexit
import contextlib
import errno
import os
import select
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from slack_cli_agent.engine.claude_interactive.tui_dialogs import (
    DEFAULT_DIALOGS,
    DEFAULT_KEY_TIMING,
    DialogKind,
    DialogSpec,
    KeyTiming,
    ScreenBuffer,
    detect_dialog,
)
from slack_cli_agent.engine.isolation import launch_form

EXIT_COMMAND = "/exit\r"
READ_CHUNK = 65536
POLL_INTERVAL = 0.5
TERMINATE_GRACE = 3.0


class PtyBackend(Protocol):
    def read(self, timeout: float) -> bytes:
        """Wait up to timeout for output; b"" when nothing arrived or at EOF."""
        ...

    def write(self, data: str) -> None: ...

    def send_exit(self) -> None: ...

    def terminate(self, grace: float = TERMINATE_GRACE) -> None: ...

    def poll(self) -> int | None: ...

    @property
    def returncode(self) -> int | None: ...


class Terminable(Protocol):
    def terminate(self, grace: float = TERMINATE_GRACE) -> None: ...


class LiveBackends:
    """Interactive children that have been spawned and not yet reaped.

    A worker that exits (SIGTERM restart, atexit) while a turn is mid-flight
    would leave the claude process group, teammates and tool children
    running, because each child is in its own session.
    """

    def __init__(self) -> None:
        self._items: dict[int, Terminable] = {}
        self._lock = threading.Lock()

    def add(self, backend: Terminable) -> None:
        with self._lock:
            self._items[id(backend)] = backend

    def discard(self, backend: Terminable) -> None:
        with self._lock:
            self._items.pop(id(backend), None)

    def snapshot(self) -> list[Terminable]:
        with self._lock:
            return list(self._items.values())

    def terminate_all(self, grace: float = 1.0) -> None:
        """Kills every live group; one failing backend does not stop the rest."""
        with self._lock:
            items = list(self._items.values())
            self._items.clear()
        for backend in items:
            with contextlib.suppress(Exception):
                backend.terminate(grace=grace)


LIVE_BACKENDS = LiveBackends()
atexit.register(LIVE_BACKENDS.terminate_all)


def terminate_live_interactive() -> None:
    """For worker shutdown: ends every interactive claude group still running."""
    LIVE_BACKENDS.terminate_all()


class Clock(Protocol):
    def now(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class PosixPtyBackend:
    def __init__(self, process: subprocess.Popen[bytes], master_fd: int) -> None:
        self._process = process
        self._master = master_fd
        self._pgid = process.pid
        self._eof = False
        self._closed = False
        # A gate kill from another thread must not close the fd under a read or write.
        self._io_lock = threading.RLock()

    @classmethod
    def spawn(cls, argv: Sequence[str], env: Mapping[str, str], cwd: str) -> PosixPtyBackend:
        master, slave = os.openpty()
        try:
            os.set_blocking(master, False)
            launch_argv, child_env = launch_form(list(argv), env)
            process = subprocess.Popen(
                launch_argv,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=child_env,
                cwd=cwd,
                start_new_session=True,
                close_fds=True,
            )
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        backend = cls(process, master)
        LIVE_BACKENDS.add(backend)
        return backend

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def process_group(self) -> int:
        return self._pgid

    def read(self, timeout: float) -> bytes:
        with self._io_lock:
            return self._read_locked(timeout)

    def _read_locked(self, timeout: float) -> bytes:
        if self._eof or self._closed:
            return b""
        ready, _, _ = select.select([self._master], [], [], max(timeout, 0.0))
        if not ready:
            return b""
        try:
            data = os.read(self._master, READ_CHUNK)
        except BlockingIOError:
            return b""
        except OSError as error:
            if error.errno == errno.EIO:
                self._eof = True
                return b""
            raise
        if not data:
            self._eof = True
        return data

    def write(self, data: str) -> None:
        with self._io_lock:
            if self._closed:
                return
            try:
                os.write(self._master, data.encode("utf-8"))
            except OSError as error:
                if error.errno not in (errno.EIO, errno.EBADF):
                    raise

    def send_exit(self) -> None:
        self.write(EXIT_COMMAND)

    def poll(self) -> int | None:
        return self._process.poll()

    @property
    def returncode(self) -> int | None:
        return self._process.returncode

    def _group_alive(self) -> bool:
        try:
            os.killpg(self._pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def terminate(self, grace: float = TERMINATE_GRACE) -> None:
        """SIGTERM the whole group, SIGKILL whatever is left after grace; always reaps the group."""
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self._pgid, signal.SIGTERM)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            self._process.poll()
            if not self._group_alive():
                break
            time.sleep(0.05)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self._pgid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._process.wait(timeout=5)
        self.close()
        LIVE_BACKENDS.discard(self)

    def close(self) -> None:
        with self._io_lock:
            if self._closed:
                return
            self._closed = True
            with contextlib.suppress(OSError):
                os.close(self._master)


@dataclass
class FakeClock:
    time: float = 0.0
    sleeps: list[float] = field(default_factory=list)

    def now(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.time += seconds


@dataclass
class ScriptedChunk:
    data: str
    # Released only once at least this many writes have been recorded.
    after_writes: int = 0


class FakePtyBackend:
    """Replays scripted screen chunks and records written keys."""

    def __init__(
        self,
        script: Sequence[ScriptedChunk | str],
        clock: FakeClock | None = None,
        exit_code_when_drained: int | None = None,
    ) -> None:
        self._script = [ScriptedChunk(step) if isinstance(step, str) else step for step in script]
        self._clock = clock
        self._exit_when_drained = exit_code_when_drained
        self.written: list[str] = []
        self.exit_sent = False
        self.terminated = False
        self.terminate_graces: list[float] = []
        self._returncode: int | None = None

    def read(self, timeout: float) -> bytes:
        if self._script and len(self.written) >= self._script[0].after_writes:
            return self._script.pop(0).data.encode("utf-8")
        if not self._script and self._exit_when_drained is not None and self._returncode is None:
            self._returncode = self._exit_when_drained
        if self._clock is not None:
            self._clock.sleep(timeout)
        return b""

    def write(self, data: str) -> None:
        self.written.append(data)

    def send_exit(self) -> None:
        self.exit_sent = True
        self.written.append(EXIT_COMMAND)
        self._returncode = 0

    def terminate(self, grace: float = TERMINATE_GRACE) -> None:
        self.terminated = True
        self.terminate_graces.append(grace)
        self._returncode = -signal.SIGTERM

    def poll(self) -> int | None:
        return self._returncode

    @property
    def returncode(self) -> int | None:
        return self._returncode


class StartupStatus(Enum):
    READY = "ready"
    UNKNOWN_DIALOG = "unknown_dialog"
    EXITED = "exited"
    TIMEOUT = "timeout"


@dataclass(frozen=True)
class StartupResult:
    status: StartupStatus
    handled: tuple[str, ...] = ()
    screen_tail: str = ""
    returncode: int | None = None


def _answer_dialog(backend: PtyBackend, spec: DialogSpec, clock: Clock, timing: KeyTiming) -> None:
    clock.sleep(timing.before)
    for key in spec.keys:
        backend.write(key)
        clock.sleep(timing.between)


def drive_startup(
    backend: PtyBackend,
    clock: Clock,
    deadline: float,
    delivered: Callable[[], bool],
    dialogs: tuple[DialogSpec, ...] = DEFAULT_DIALOGS,
    timing: KeyTiming = DEFAULT_KEY_TIMING,
    poll_interval: float = POLL_INTERVAL,
) -> StartupResult:
    """Answer known startup dialogs until the prompt has been delivered.

    deadline is absolute on the clock's scale. An unknown dialog before
    delivery aborts so the caller can fall back to a non-interactive run.
    """
    screen = ScreenBuffer()
    handled: list[str] = []
    answered_once: set[str] = set()

    def result(status: StartupStatus, tail: str = "") -> StartupResult:
        return StartupResult(status, tuple(handled), tail, backend.returncode)

    while True:
        if delivered():
            return result(StartupStatus.READY)
        if backend.poll() is not None:
            return result(StartupStatus.EXITED, screen.text[-800:])
        if clock.now() >= deadline:
            return result(StartupStatus.TIMEOUT, screen.text[-800:])
        chunk = backend.read(poll_interval)
        if chunk:
            screen.feed(chunk)
        match = detect_dialog(screen.text, dialogs, frozenset(answered_once))
        if match.kind is DialogKind.UNKNOWN:
            return result(StartupStatus.UNKNOWN_DIALOG, match.tail)
        if match.kind is DialogKind.KNOWN and match.spec is not None:
            _answer_dialog(backend, match.spec, clock, timing)
            handled.append(match.spec.label)
            answered_once.add(match.spec.label)
            screen.clear()
