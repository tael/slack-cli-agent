"""One tool-less helper call that returns at its result event, and one process kept waiting for the next call."""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ..engine.claude_sdk import PRINT_FLAG, Launch, call_argv, load_bridge, sdk_env
from ..engine.stream_json import StreamJsonRun
from ..engine.turn_cancel import register_kill
from ..engine.warm import WarmProcess
from ..guard.claude_call import SDK_CALLS_ENV
from .errors import ConfigError
from .oneshot_claude import OneShotResult
from .spawn import TaskSpawner, ThreadTaskSpawner

log = logging.getLogger(__name__)

MAX_AGE_SEC = 1800.0
#: Added to a process's own deadline, which only has to end one that nobody ended.
DEADLINE_MARGIN_SEC = 30.0

#: Why a call did not use the waiting process: values of the audit field `fast_path_prewarm_miss`.
MISS_NOT_OPEN = "not_open"
MISS_NONE_READY = "none_ready"
MISS_DEAD = "dead"
MISS_EXPIRED = "expired"
MISS_COMMAND = "command_changed"
MISS_ENV = "env_changed"

START_ERRORS = (OSError, ValueError, LookupError, RuntimeError, subprocess.SubprocessError, ConfigError)


class WaitingProcess(WarmProcess, Protocol):
    def alive(self) -> bool: ...


@dataclass(frozen=True)
class CallSpec:
    """What the process is started with; a waiting one serves only a call with an equal spec."""

    command: tuple[str, ...]
    cwd: Path
    #: Holds credentials, so it stays out of the repr.
    env: Mapping[str, str] = field(repr=False)


def start_waiting(spec: CallSpec, lifetime_sec: float) -> WaitingProcess:
    """Starts the `<binary> -p ...` command so that it waits for its prompt on stdin."""
    argv, _ = call_argv(spec.command)
    deadline = lifetime_sec + DEADLINE_MARGIN_SEC
    bridge = load_bridge() if spec.env.get(SDK_CALLS_ENV) == "1" else None
    if bridge is not None:
        session: WaitingProcess = bridge.SdkRun(
            Launch(argv, str(spec.cwd), deadline, sdk_env(spec.env), lambda _stdout: True),
        )
        return session
    return StreamJsonRun(
        [argv[0], PRINT_FLAG, *argv[1:]], str(spec.cwd), deadline, spec.env, lambda _stdout: True, stdin_input=True,
    )


def _end_now(run: WaitingProcess) -> None:
    with contextlib.suppress(OSError):
        os.killpg(run.pid, signal.SIGKILL)
    run.cancel()


def answer(run: WaitingProcess, prompt: str, timeout_sec: float) -> OneShotResult:
    """Hands the prompt over and returns at the result event; the process then exits by itself."""
    expired = threading.Event()

    def expire() -> None:
        expired.set()
        _end_now(run)

    timer = threading.Timer(timeout_sec, expire)
    timer.daemon = True
    timer.start()
    # A process started before the turn is not registered with the turn's cancel.
    withdraw = register_kill(lambda: _end_now(run))
    try:
        run.send_prompt(prompt)
        done = run.result()
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        _end_now(run)
        return OneShotResult(timed_out=expired.is_set(), error=type(exc).__name__)
    finally:
        timer.cancel()
        withdraw()
    return OneShotResult(stdout=done.stdout, returncode=done.returncode, timed_out=expired.is_set())


@dataclass(frozen=True)
class _Held:
    run: WaitingProcess
    spec: CallSpec
    started_at: float


class Standby:
    """Keeps at most one waiting process between open() and close(); each process is given out once.

    `spec` returns None when there is nothing to keep ready.
    """

    def __init__(
        self, spec: Callable[[], CallSpec | None], *, max_age_sec: float = MAX_AGE_SEC,
        spawner: TaskSpawner | None = None, now: Callable[[], float] = time.time,
    ) -> None:
        self._spec = spec
        self._max_age = max_age_sec
        self._spawner = spawner or ThreadTaskSpawner()
        self._now = now
        self._lock = threading.Lock()
        self._renewing = threading.Lock()
        self._open = False
        self._held: _Held | None = None
        self._timer: threading.Timer | None = None

    def open(self) -> None:
        self._open = True
        self.refresh()

    def refresh(self) -> None:
        """Gets a usable process ready in the background."""
        if self._open:
            self._spawner.spawn("standby-call", self._renew)

    def take(self, spec: CallSpec) -> tuple[WaitingProcess | None, str]:
        """The waiting process when it fits `spec`, else None and the reason."""
        with self._lock:
            if not self._open:
                return None, MISS_NOT_OPEN
            held, self._held = self._held, None
        if held is None:
            return None, MISS_NONE_READY
        miss = self._unusable(held, spec)
        if miss:
            self._spawner.spawn("standby-call-drop", held.run.cancel)
            return None, miss
        return held.run, ""

    def close(self) -> None:
        with self._lock:
            self._open = False
            held, self._held = self._held, None
            if self._timer is not None:
                self._timer.cancel()
        if held is not None:
            _end_now(held.run)

    def _unusable(self, held: _Held, spec: CallSpec) -> str:
        if not held.run.alive():
            return MISS_DEAD
        # Wall clock: the monotonic clock stops while the machine sleeps.
        if self._now() - held.started_at >= self._max_age:
            return MISS_EXPIRED
        if (held.spec.command, held.spec.cwd) != (spec.command, spec.cwd):
            return MISS_COMMAND
        return "" if held.spec.env == spec.env else MISS_ENV

    def _renew(self) -> None:
        with self._renewing:
            try:
                self._replace_unusable(self._spec())
            except START_ERRORS:
                log.warning("대기 호출 프로세스를 띄우지 못했다", exc_info=True)
            self._schedule()

    def _replace_unusable(self, spec: CallSpec | None) -> None:
        with self._lock:
            held = self._held
            if held is not None and spec is not None and not self._unusable(held, spec):
                return
            self._held = None
        if held is not None:
            held.run.cancel()
        if spec is None or not self._open:
            return
        fresh = _Held(start_waiting(spec, self._max_age), spec, self._now())
        with self._lock:
            if self._open:
                self._held = fresh
                return
        _end_now(fresh.run)

    def _schedule(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            if not self._open:
                return
            left = self._max_age
            if self._held is not None:
                left = max(1.0, self._held.started_at + self._max_age - self._now())
            self._timer = threading.Timer(left, self.refresh)
            self._timer.daemon = True
            self._timer.start()
