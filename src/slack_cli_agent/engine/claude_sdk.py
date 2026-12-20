"""The ClaudeEngine side of the SDK-driven turn: the profile option and the transport it selects.

The option rides on type `claude` instead of a type of its own because the
claude name is matched in many places (settings file, environment policy,
transcript reader, pipeline). Output stays stream-json and the argv is the one
the engine already builds; the SDK only carries the events in.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from slack_cli_agent.engine.claude_stream_mixin import StreamJsonTurnMixin
from slack_cli_agent.engine.stream import StreamedProcess
from slack_cli_agent.engine.stream_json import SettledCheck, run_until_result
from slack_cli_agent.engine.warm import MISS_SDK_ON

if TYPE_CHECKING:
    from slack_cli_agent.engine.base import EngineRequest
    from slack_cli_agent.engine.transport import Transport

log = logging.getLogger(__name__)

SDK_OPTION = "sdk"
ENTRYPOINT_ENV = "CLAUDE_CODE_ENTRYPOINT"
ENTRYPOINT_VALUE = "sdk-py"
BRIDGE_MODULE = "slack_cli_agent.engine.claude_sdk_bridge"


def sdk_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """The engine's own environment plus the SDK entrypoint marker; nothing is inherited from os.environ."""
    return {**(env or {}), ENTRYPOINT_ENV: ENTRYPOINT_VALUE}


def sdk_argv(cmd: list[str]) -> list[str]:
    """The argv the SDK run uses: exactly the engine's, which already asks for stream-json events."""
    if "--output-format" not in cmd or cmd[cmd.index("--output-format") + 1 : cmd.index("--output-format") + 2] != [
        "stream-json"
    ]:
        raise ValueError("SDK turn needs --output-format stream-json in the command")
    return list(cmd)


@dataclass(frozen=True)
class Launch:
    """What one engine process is started with."""

    cmd: list[str]
    cwd: str
    timeout: float
    env: Mapping[str, str]
    settled: SettledCheck


@dataclass
class SdkTransport:
    """Runs one turn through claude-agent-sdk; without the package it runs as the stream-json option would."""

    settled: SettledCheck

    def run(
        self, cmd: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None,
        on_stdout_line: Callable[[str], None] | None = None,
    ) -> StreamedProcess:
        try:
            bridge = importlib.import_module(BRIDGE_MODULE)
        except ImportError:
            log.warning("claude-agent-sdk 를 불러오지 못해 stream-json 경로로 턴을 돌린다", exc_info=True)
            return run_until_result(cmd, cwd, timeout, env, self.settled, on_stdout_line)
        launch = Launch(sdk_argv(cmd), cwd, timeout, sdk_env(env), self.settled)
        result: StreamedProcess = bridge.run_turn(launch, on_stdout_line)
        return result


class SdkTurnMixin(StreamJsonTurnMixin):
    """Needs `spec` and `wants_interactive` from the engine it is mixed into."""

    def sdk_enabled(self, request: EngineRequest) -> bool:
        """The profile option is exactly true and the turn runs as -p, which is the only mode that reads it."""
        return self._option_on(SDK_OPTION) and not cast("Any", self).wants_interactive(request)

    def stream_json_enabled(self, request: EngineRequest) -> bool:
        return self.sdk_enabled(request) or super().stream_json_enabled(request)

    def transport_for(self, request: EngineRequest) -> Transport | None:
        if self.sdk_enabled(request):
            return SdkTransport(self.result_is_final)
        return super().transport_for(request)

    def can_warm(self, request: EngineRequest) -> bool:
        return not self.sdk_enabled(request) and super().can_warm(request)

    def warm_block_reason(self, request: EngineRequest) -> str:
        if self.sdk_enabled(request):
            return MISS_SDK_ON
        return super().warm_block_reason(request)
