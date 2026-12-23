"""A helper `claude -p` command run as one SDK session, with the output that command would have printed.

Imported only through guard/claude_call: it needs the optional `sdk` extra.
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
from .claude_sdk import PRINT_FLAG, Launch, sdk_env
from .claude_sdk_bridge import SdkRun, finish_turn

FORMAT_FLAG = "--output-format"
TEXT, JSON, STREAM_JSON = "text", "json", "stream-json"


def call_argv(cmd: Sequence[str]) -> tuple[list[str], str]:
    """The `<binary> -p ...` command as the SDK starts it, and the output format it asked for."""
    if len(cmd) < 2 or cmd[1] != PRINT_FLAG:
        raise ValueError("보조 호출의 명령은 `<실행 파일> -p ...` 형태여야 한다")
    flags = [flag for flag in cmd[2:] if flag != "--verbose"]
    wanted = TEXT
    if FORMAT_FLAG in flags:
        at = flags.index(FORMAT_FLAG)
        wanted = flags[at + 1]
        del flags[at:at + 2]
    return [cmd[0], *flags, "--input-format", STREAM_JSON, FORMAT_FLAG, STREAM_JSON, "--verbose"], wanted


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
