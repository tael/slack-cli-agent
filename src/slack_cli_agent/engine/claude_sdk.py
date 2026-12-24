"""The ClaudeEngine side of the SDK-driven turn: the profile opt-out, the argv and the transport it selects.

The option rides on type `claude` instead of a type of its own because the
claude name is matched in many places (settings file, environment policy,
transcript reader, pipeline). The flags are the ones the engine already
builds; the SDK opens the connection, sends the prompt and reads the events.
"""

from __future__ import annotations

import importlib
import itertools
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from slack_cli_agent.engine.claude_stream_mixin import StreamJsonTurnMixin
from slack_cli_agent.engine.stream import StreamedProcess
from slack_cli_agent.engine.stream_json import SettledCheck, run_until_result

if TYPE_CHECKING:
    from slack_cli_agent.engine.base import EngineRequest
    from slack_cli_agent.engine.transport import Transport
    from slack_cli_agent.engine.warm import WarmProcess

log = logging.getLogger(__name__)

SDK_OPTION = "sdk"
ENTRYPOINT_ENV = "CLAUDE_CODE_ENTRYPOINT"
ENTRYPOINT_VALUE = "sdk-py"
BRIDGE_MODULE = "slack_cli_agent.engine.claude_sdk_bridge"
PRINT_FLAG = "-p"
FORMAT_FLAG = "--output-format"
STREAM_JSON = "stream-json"


def sdk_selected(options: Mapping[str, Any]) -> bool:
    """The SDK runs claude unless the profile says `"sdk": false`."""
    return options.get(SDK_OPTION) is not False


def sdk_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """The engine's own environment plus the SDK entrypoint marker; nothing is inherited from os.environ."""
    return {**(env or {}), ENTRYPOINT_ENV: ENTRYPOINT_VALUE}


def sdk_argv(cmd: list[str]) -> list[str]:
    """The engine's `<binary> -p ... -- <prompt>` as the SDK starts it: no print flag, the prompt over stdin."""
    if len(cmd) < 4 or cmd[1] != PRINT_FLAG or cmd[-2] != "--":
        raise ValueError("SDK 턴의 명령은 `<실행 파일> -p ... -- <프롬프트>` 형태여야 한다")
    flags = cmd[2:-2]
    if ("--output-format", "stream-json") not in itertools.pairwise(flags):
        raise ValueError("SDK 턴의 명령에는 --output-format stream-json 이 있어야 한다")
    return [cmd[0], *flags, "--input-format", "stream-json"]


def call_argv(cmd: Sequence[str]) -> tuple[list[str], str]:
    """The `<binary> -p ...` command as the SDK starts it, and the output format it asked for."""
    if len(cmd) < 2 or cmd[1] != PRINT_FLAG:
        raise ValueError("보조 호출의 명령은 `<실행 파일> -p ...` 형태여야 한다")
    flags = [flag for flag in cmd[2:] if flag != "--verbose"]
    wanted = "text"
    if FORMAT_FLAG in flags:
        at = flags.index(FORMAT_FLAG)
        wanted = flags[at + 1]
        del flags[at:at + 2]
    return [cmd[0], *flags, "--input-format", STREAM_JSON, FORMAT_FLAG, STREAM_JSON, "--verbose"], wanted


@dataclass(frozen=True)
class Launch:
    """What one engine process is started with."""

    cmd: list[str]
    cwd: str
    timeout: float
    env: Mapping[str, str]
    settled: SettledCheck


def load_bridge() -> Any | None:
    """The module that needs claude-agent-sdk, or None when it cannot be imported."""
    try:
        return importlib.import_module(BRIDGE_MODULE)
    except ImportError:
        log.warning("claude-agent-sdk 를 불러오지 못해 stream-json 경로로 턴을 돌린다", exc_info=True)
        return None


@dataclass
class SdkTransport:
    """Runs one turn through claude-agent-sdk; without the package it runs as the stream-json option would."""

    settled: SettledCheck

    def run(
        self, cmd: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None,
        on_stdout_line: Callable[[str], None] | None = None,
    ) -> StreamedProcess:
        bridge = load_bridge()
        if bridge is None:
            return run_until_result(cmd, cwd, timeout, env, self.settled, on_stdout_line)
        launch = Launch(sdk_argv(cmd), cwd, timeout, sdk_env(env), self.settled)
        result: StreamedProcess = bridge.run_turn(launch, cmd[-1], on_stdout_line)
        return result


class SdkTurnMixin(StreamJsonTurnMixin):
    """Needs `spec` and `wants_interactive` from the engine it is mixed into."""

    def sdk_enabled(self, request: EngineRequest) -> bool:
        """The profile does not opt out and the turn is not an interactive one."""
        return sdk_selected(cast("Any", self).spec.options) and not cast("Any", self).wants_interactive(request)

    def stream_json_enabled(self, request: EngineRequest) -> bool:
        return self.sdk_enabled(request) or super().stream_json_enabled(request)

    def transport_for(self, request: EngineRequest) -> Transport | None:
        if self.sdk_enabled(request):
            return SdkTransport(self.result_is_final)
        return super().transport_for(request)

    def warm_form(self, cmd: list[str], request: EngineRequest) -> list[str] | None:
        form = super().warm_form(cmd, request)
        return sdk_argv(cmd) if form is not None and self.sdk_enabled(request) else form

    def start_warm(
        self, request: EngineRequest, argv: list[str], timeout: float, env: Mapping[str, str],
    ) -> WarmProcess:
        bridge = load_bridge() if self.sdk_enabled(request) else None
        if bridge is None:
            return super().start_warm(request, argv, timeout, env)
        launch = Launch(argv, str(request.workdir), timeout, sdk_env(env), self.result_is_final)
        process: WarmProcess = bridge.SdkRun(launch)
        return process
