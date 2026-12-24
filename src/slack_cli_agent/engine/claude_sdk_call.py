"""A helper `claude -p` command run as one SDK session, with the output that command would have printed.

Imported only through guard/claude_call: importing claude-agent-sdk is slow.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from .claude_result import result_event
from .claude_sdk import STREAM_JSON, Launch, call_argv, sdk_env
from .claude_sdk_bridge import SdkRun, finish_turn

TEXT, JSON = "text", "json"


def as_printed(stdout: str, wanted: str) -> tuple[str, bool]:
    """What the print mode writes for this stream in the `wanted` format, and whether the call failed."""
    event = result_event(stdout)
    if event is not None and event.get("type") != "result":
        event = None
    failed = event is None or bool(event.get("is_error"))
    if wanted == STREAM_JSON:
        return stdout, failed
    if event is None:
        return "", failed
    if wanted == JSON:
        return json.dumps(event, ensure_ascii=False) + "\n", failed
    return f"{event.get('result') or ''}\n", failed


class SdkProcess:
    """The part of subprocess.Popen the helper callers use, over an SDK session.

    The process is started and connects at once. With `until_exit` false,
    communicate() returns at the result and the process ends by itself.
    """

    def __init__(
        self, cmd: Sequence[str], *, env: Mapping[str, str], timeout: float, cwd: str | Path | None = None,
        until_exit: bool = True,
    ) -> None:
        argv, self._wanted = call_argv(cmd)
        self._run = SdkRun(
            Launch(argv, str(cwd or os.getcwd()), timeout, sdk_env(env), lambda _stdout: not until_exit),
        )
        self.returncode: int | None = None

    @property
    def pid(self) -> int:
        return self._run.pid

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int | None:
        self._run.ended.wait(timeout)
        return self.returncode

    def discard(self) -> None:
        """Ends and reaps a process nobody will collect."""
        with contextlib.suppress(OSError):
            os.killpg(self.pid, signal.SIGKILL)
        self._run.cancel()

    def communicate(self, prompt: str | None = None, /, timeout: float | None = None) -> tuple[str, str]:
        """TimeoutExpired comes at the deadline set at the start, with the process group already ended."""
        del timeout
        if self.returncode is not None:
            return "", ""
        try:
            done = finish_turn(self._run, prompt or "")
        except subprocess.TimeoutExpired:
            self.returncode = -1
            raise
        out, failed = as_printed(done.stdout, self._wanted)
        self.returncode = done.returncode or int(failed)
        return out, done.stderr
