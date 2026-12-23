"""A tool-less one-shot `claude -p` the bot launches beside a turn.

Shared by every bot-side side call that needs one short model answer (the
plan prestart, a separate ack call): the caller gives the env, the time limit
and gets the process group cleaned up whichever way the call ends.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..guard.claude_call import HelperProcess, start_claude

#: A one-shot run reads its own cache write back never, and the auto-memory
#: index of the work directory is not its input.
ONE_SHOT_ENV = {"DISABLE_PROMPT_CACHING": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
DEFAULT_BINARY = "~/.local/bin/claude"

#: A process forked while killpg runs can miss the signal yet stay in the group
#: and keep the stdout pipe open, so run() would wait for it until the timeout.
#: Repeating the signal after the fork has landed reaches it.
KILL_GROUP_ROUNDS = 3
KILL_GROUP_GAP_SEC = 0.05
KILL_REAP_SEC = 5.0


@dataclass(frozen=True)
class OneShotResult:
    stdout: str = ""
    returncode: int | None = None
    timed_out: bool = False
    cancelled: bool = False
    elapsed_sec: float = 0.0
    #: Exception type name when the process could not be started or read.
    error: str = ""


def claude_executable(binary: str | Path | None, env: Mapping[str, str] | None = None) -> str:
    """The configured binary, else `claude` on the env's PATH, else the default install path."""
    if binary:
        return str(binary)
    found = shutil.which("claude", path=(env or {}).get("PATH") or None)
    return found or os.path.expanduser(DEFAULT_BINARY)


class OneShotClaude:
    """One run; `run()` blocks and may be called from a worker thread, `kill()` from any thread."""

    def __init__(
        self, prompt: str, *, model: str, env: Mapping[str, str], timeout_sec: float,
        json_schema: Mapping[str, Any] | None = None, executable: str = "claude",
        cwd: Path | None = None,
        popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
    ) -> None:
        self._prompt = prompt
        self._env = {**env, **ONE_SHOT_ENV}
        self._timeout = timeout_sec
        self._cwd = cwd
        self._popen = popen
        self._command = [
            executable, "-p", "--model", model, "--tools", "", "--strict-mcp-config",
            "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "", "--output-format", "json",
            *(["--json-schema", json.dumps(json_schema)] if json_schema is not None else []),
        ]
        self._lock = threading.Lock()
        self._proc: HelperProcess | None = None
        self._cancelled = False

    @property
    def command(self) -> list[str]:
        return list(self._command)

    @property
    def env(self) -> dict[str, str]:
        return dict(self._env)

    def use_effort(self, effort: str) -> None:
        """Pass --effort on the run; "" keeps the CLI default."""
        if effort:
            self._command += ["--effort", effort]

    def use_system_prompt(self, text: str) -> None:
        """Replace the CLI's own system prompt on the run."""
        self._command += ["--system-prompt", text]

    def run(self) -> OneShotResult:
        started = time.monotonic()
        with self._lock:
            if self._cancelled:
                return OneShotResult(cancelled=True)
            try:
                self._proc = start_claude(
                    self._command, env=self._env, timeout=self._timeout, cwd=self._cwd, popen=self._popen,
                )
            except OSError as exc:
                return OneShotResult(error=type(exc).__name__, elapsed_sec=time.monotonic() - started)
            proc = self._proc
        try:
            out, _ = proc.communicate(self._prompt, timeout=self._timeout)
        except subprocess.TimeoutExpired:
            self._kill_group(proc)
            proc.communicate()
            return OneShotResult(timed_out=True, elapsed_sec=time.monotonic() - started)
        except OSError as exc:
            self._kill_group(proc)
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=KILL_REAP_SEC)
            return OneShotResult(error=type(exc).__name__, elapsed_sec=time.monotonic() - started)
        return OneShotResult(
            stdout=out or "", returncode=proc.returncode, cancelled=self._cancelled,
            elapsed_sec=time.monotonic() - started,
        )

    def kill(self) -> None:
        with self._lock:
            self._cancelled = True
            proc = self._proc
        if proc is not None:
            self._kill_group(proc)

    @staticmethod
    def _kill_group(proc: HelperProcess) -> None:
        for attempt in range(KILL_GROUP_ROUNDS):
            if attempt:
                time.sleep(KILL_GROUP_GAP_SEC)
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                return
