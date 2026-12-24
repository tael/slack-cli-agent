"""Runs an engine subprocess, optionally handing each stdout line to a callback.

Every engine run goes through here, with or without the callback. The
callback is for engines that write their own progress events to stdout
(Engine.streams_progress); the deadline below is why the runs without one
come here too. subprocess.run() enforces its limit through
Popen.wait(timeout=), and it leaves the engine's own tool subprocesses
untouched.

Both pipes are drained by reader threads. Doing stdout in this thread and
stderr nowhere would deadlock as soon as an engine fills the stderr pipe
buffer, and waiting on the process before draining would deadlock on
stdout -- the same reason subprocess.run() uses communicate().
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from typing import IO, Any

from ..core.audit_execution_path import INTERACTIVE_RAW_KEY, interactive_block_of_output
from .isolation import launch_form
from .signal_ledger import (
    LEDGER,
    SOURCE_DEADLINE,
    SOURCE_DRAIN_CLEANUP,
    SOURCE_TURN_STOP,
)
from .turn_cancel import register_kill

log = logging.getLogger(__name__)

#: Reader threads end when their pipes close; this only keeps a stuck
#: thread from holding the request.
_DRAIN_TIMEOUT_SEC = 5.0

#: Time between SIGTERM and SIGKILL at the deadline. SIGTERM lets the CLI
#: flush its session record and final event; SIGKILL then reaches whatever
#: ignored it.
TERM_GRACE_SEC = 5.0


class StreamedProcess(subprocess.CompletedProcess[str]):
    """CompletedProcess plus whether the output collection was cut short."""

    def __init__(
        self, args: list[str], returncode: int, stdout: str, stderr: str, *, output_truncated: bool,
    ) -> None:
        super().__init__(args, returncode, stdout, stderr)
        #: The engine's process id, for naming who ended it.
        self.pid: int | None = None
        #: Wall-clock stamps of the run (engine_start_at, prompt_sent_at, first_output_at, first_assistant_at).
        self.timing: Mapping[str, float] = {}
        #: A process left holding the pipes after the engine exited; what it
        #: had not written by then is lost.
        self.output_truncated = output_truncated

    def with_run(self, pid: int, timing: Mapping[str, float] | None = None) -> StreamedProcess:
        self.pid = pid
        self.timing = timing or {}
        return self


def _signal_group(process: subprocess.Popen[str], sig: int, source: str) -> None:
    """Signal the whole session the engine was started in; `source` names the sender in the ledger.

    start_new_session makes the engine's pid its group id, so the group stays
    reachable after the leader itself has exited. Falls back to the child
    alone when the group cannot be reached.
    """
    LEDGER.note(process.pid, sig, source)
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        return
    except PermissionError:
        try:
            process.send_signal(sig)
        except ProcessLookupError:
            return


def stop_group(process: subprocess.Popen[str], exited: threading.Event) -> None:
    """Ends the engine group for a user stop without blocking the caller.

    SIGTERM now; SIGKILL once the grace has passed or the leader has exited,
    which reaches a tool subprocess that ignored SIGTERM. A leader that is
    already reaped means the run is over and its group id may be reused.
    """
    if process.returncode is not None:
        return
    _signal_group(process, signal.SIGTERM, SOURCE_TURN_STOP)

    def escalate() -> None:
        exited.wait(TERM_GRACE_SEC)
        _signal_group(process, signal.SIGKILL, SOURCE_TURN_STOP)

    threading.Thread(target=escalate, daemon=True, name="stop-escalate").start()


def _drain(stream: IO[str], chunks: list[str], on_line: Callable[[str], None] | None) -> None:
    with stream:
        for line in stream:
            chunks.append(line)
            if on_line is None:
                continue
            try:
                on_line(line)
            except Exception:  # noqa: BLE001 - progress display must not change the answer
                continue


def run_streaming(
    cmd: list[str],
    cwd: str,
    timeout: float,
    env: Mapping[str, str] | None,
    on_stdout_line: Callable[[str], None] | None = None,
) -> StreamedProcess:
    """subprocess.run() with an optional per-line callback on stdout.

    Raises TimeoutExpired like subprocess.run() does, but on a timer of its
    own rather than on wait(timeout=).
    """
    argv, child_env = launch_form(cmd, env)
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        # Engine CLIs read stdin before the prompt argument; an inherited open
        # stdin never gives EOF and the call hangs until timeout.
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=child_env,
        # Puts the engine and everything it spawns in their own group, so the
        # deadline below can reach the tool subprocesses too.
        start_new_session=True,
    )
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    readers = [
        threading.Thread(target=_drain, args=(process.stdout, out_chunks, on_stdout_line), daemon=True),
        threading.Thread(target=_drain, args=(process.stderr, err_chunks, None), daemon=True),
    ]
    for reader in readers:
        reader.start()
    expired = threading.Event()
    exited = threading.Event()
    withdraw_kill = register_kill(lambda: stop_group(process, exited))

    def _on_deadline() -> None:
        expired.set()
        log.warning("제한 %.0f초를 넘겨 엔진 프로세스 그룹에 종료를 요청한다 : pid=%d", timeout, process.pid)
        _signal_group(process, signal.SIGTERM, SOURCE_DEADLINE)
        if not exited.wait(TERM_GRACE_SEC):
            log.warning("종료 요청 뒤 %.0f초 안에 안 끝나 강제 종료한다 : pid=%d", TERM_GRACE_SEC, process.pid)
        # Sent even when the leader went quietly: a tool subprocess that
        # ignored SIGTERM would otherwise outlive the turn.
        _signal_group(process, signal.SIGKILL, SOURCE_DEADLINE)

    # The enforcer, not a backstop: this timer is what actually ends the turn.
    deadline = threading.Timer(timeout, _on_deadline)
    deadline.daemon = True
    deadline.start()
    try:
        returncode = process.wait()
    finally:
        exited.set()
        deadline.cancel()
        withdraw_kill()
    if expired.is_set():
        deadline.join()
    truncated = not _join_readers(readers, process)
    if expired.is_set():
        # Reported the same way subprocess.run() would, so the runner's
        # existing timeout branch handles it.
        raise subprocess.TimeoutExpired(
            cmd, timeout, output="".join(out_chunks), stderr="".join(err_chunks)
        )
    return StreamedProcess(
        cmd, returncode, "".join(out_chunks), "".join(err_chunks), output_truncated=truncated,
    ).with_run(process.pid)


def _join_readers(readers: list[threading.Thread], process: subprocess.Popen[str]) -> bool:
    """False when a reader outlived its wait.

    The engine has exited by now, so a pipe still open is held by something
    it left behind in its group. That remnant is killed, which closes the
    pipe and lets the reader return what it already has.
    """
    _join_within(readers, _DRAIN_TIMEOUT_SEC)
    if not any(reader.is_alive() for reader in readers):
        return True
    log.warning(
        "엔진이 끝난 뒤 %.0f초 안에 출력 수집이 안 끝나 남은 프로세스를 정리한다 : pid=%d",
        _DRAIN_TIMEOUT_SEC, process.pid,
    )
    _signal_group(process, signal.SIGKILL, SOURCE_DRAIN_CLEANUP)
    _join_within(readers, _DRAIN_TIMEOUT_SEC)
    return False


def _join_within(readers: list[threading.Thread], timeout: float) -> None:
    """Waits `timeout` in total for all readers, not `timeout` per reader."""
    deadline = time.monotonic() + timeout
    for reader in readers:
        reader.join(max(0.0, deadline - time.monotonic()))


def timeout_raw(stdout: str) -> dict[str, Any]:
    """What a killed run's output adds to the timeout response: the interactive block, if it printed one."""
    block = interactive_block_of_output(stdout) if stdout else None
    return {INTERACTIVE_RAW_KEY: dict(block)} if block else {}
