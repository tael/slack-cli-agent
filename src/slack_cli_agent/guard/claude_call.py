"""How a helper `claude` call is started: an SDK session where the profile's `sdk` option is on, else `claude -p`.

The helpers (fast ack, planner, judges, corrector, patch notes) run in several
processes, hooks included, so the option reaches them as an environment name.

Stdlib only: guard/plan_start runs as a bare hook script. The SDK side is
loaded by name, and only when a call uses it.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import subprocess
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from slack_cli_agent.guard.process_group import run_in_group

log = logging.getLogger(__name__)

SDK_CALLS_ENV = "SCA_CLAUDE_SDK"
SDK_CALL_MODULE = "slack_cli_agent.engine.claude_sdk_call"

#: For a one-shot `claude -p` judge. Each runs once per session, so the CLI's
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


def export_sdk_calls(on: bool, env: MutableMapping[str, str]) -> None:
    """Sets the switch for this process and what it starts, or removes an inherited one."""
    if on:
        env[SDK_CALLS_ENV] = "1"
    else:
        env.pop(SDK_CALLS_ENV, None)


def sdk_process(env: Mapping[str, str]) -> Callable[..., Any] | None:
    """SdkProcess when `env` asks for it and the optional `sdk` extra is installed."""
    if env.get(SDK_CALLS_ENV) != "1":
        return None
    try:
        started: Callable[..., Any] = importlib.import_module(SDK_CALL_MODULE).SdkProcess
    except ImportError:
        log.warning("claude-agent-sdk 를 불러오지 못해 보조 호출을 claude -p 로 돌린다", exc_info=True)
        return None
    return started


def start_claude(
    cmd: Sequence[str], *, env: Mapping[str, str], timeout: float, cwd: str | Path | None = None,
    popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
) -> HelperProcess:
    """Starts a `<binary> -p ...` helper call in its own process group; communicate() takes the prompt.

    An SDK session counts `timeout` from here, so the caller passes the limit it gives communicate().
    """
    sdk = sdk_process(env)
    if sdk is not None:
        process: HelperProcess = sdk(cmd, env=env, timeout=timeout, cwd=cwd)
        return process
    return popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True, env=env, cwd=cwd,
    )


def run_claude(
    cmd: Sequence[str], *, input_text: str, timeout: float, env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """run_in_group for a helper `claude` call."""
    sdk = sdk_process(os.environ if env is None else env)
    if sdk is None:
        return run_in_group(cmd, input_text=input_text, timeout=timeout, env=env)
    process = sdk(cmd, env=os.environ if env is None else env, timeout=timeout)
    out, err = process.communicate(input_text)
    return subprocess.CompletedProcess(cmd, process.returncode, out, err)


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
