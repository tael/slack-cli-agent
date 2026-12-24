"""How a helper `claude` call is started: one SDK session per call.

Stdlib only: guard/plan_steps runs as a bare script, and importing the SDK is
slow. The SDK side is loaded by name when a call starts.
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

SDK_CALL_MODULE = "slack_cli_agent.engine.claude_sdk_call"

#: For a one-shot `claude` judge. Each runs once per session, so the CLI's
#: default 1-hour cache write (billed at twice the input rate) is never read
#: back, and the auto-memory index of the work directory is not its input.
ONE_SHOT_JUDGE_ENV = {"DISABLE_PROMPT_CACHING": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}


class HelperProcess(Protocol):
    """What the callers use of subprocess.Popen."""

    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    def poll(self) -> int | None: ...

    def wait(self, timeout: float | None = None) -> int | None: ...

    def communicate(self, prompt: str | None = None, /, timeout: float | None = None) -> tuple[str, str]: ...


def sdk_process() -> Callable[..., Any]:
    """The SdkProcess class; OSError, like a missing binary, when claude-agent-sdk cannot be imported."""
    try:
        started: Callable[..., Any] = importlib.import_module(SDK_CALL_MODULE).SdkProcess
    except ImportError as exc:
        raise OSError("claude-agent-sdk 를 불러오지 못해 보조 호출을 실행할 수 없다") from exc
    return started


def start_claude(
    cmd: Sequence[str], *, env: Mapping[str, str], timeout: float, cwd: str | Path | None = None,
) -> HelperProcess:
    """Starts a helper call in its own process group; communicate() takes the prompt.

    The session counts `timeout` from here, so the caller passes the limit it gives communicate().
    """
    process: HelperProcess = sdk_process()(cmd, env=env, timeout=timeout, cwd=cwd)
    return process


def run_claude(
    cmd: Sequence[str], *, input_text: str, timeout: float, env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """subprocess.run for a helper `claude` call; a timeout ends the whole process group."""
    process = start_claude(cmd, env=os.environ if env is None else env, timeout=timeout)
    out, err = process.communicate(input_text)
    return subprocess.CompletedProcess(cmd, process.returncode or 0, out, err)


def result_event(stdout: str) -> dict[str, Any] | None:
    """The result object of a CLI ``--output-format json`` run.

    The CLI emits either a single result object or an array of events ending
    in one (engine/claude_result has the same rule; hooks stay stdlib-only, so
    they use this copy).
    """
    try:
        result = json.loads(stdout)
    except ValueError:
        return None
    if isinstance(result, list):
        result = next(
            (e for e in reversed(result) if isinstance(e, dict) and e.get("type") == "result"),
            None,
        )
    return result if isinstance(result, dict) else None
