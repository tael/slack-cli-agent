"""The ClaudeEngine side of stream-json output: the profile option, the command flags and the early-return check."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.stream_json import StreamJsonRun, StreamJsonTransport
from slack_cli_agent.engine.warm import MISS_INTERACTIVE, MISS_PREWARM_OFF, MISS_STREAM_JSON_OFF
from slack_cli_agent.prompt.sections import is_silent

if TYPE_CHECKING:
    from collections.abc import Mapping

    from slack_cli_agent.engine.base import EngineRequest
    from slack_cli_agent.engine.transport import Transport
    from slack_cli_agent.engine.warm import WarmProcess

STREAM_JSON_OPTION = "stream_json"
PREWARM_OPTION = "prewarm"


class StreamJsonTurnMixin:
    """Needs `spec`, `parse`, `wants_interactive` and the interactive mixin's `transport_for`."""

    def output_format_args(self, request: EngineRequest) -> list[str]:
        if self.stream_json_enabled(request):
            return ["--output-format", "stream-json", "--verbose"]
        return ["--output-format", "json"]

    def stream_json_enabled(self, request: EngineRequest) -> bool:
        """The profile option is exactly true and the turn runs as -p, which is the only mode that reads it."""
        return self._option_on(STREAM_JSON_OPTION) and not self.wants_interactive(request)  # type: ignore[attr-defined]

    def _option_on(self, name: str) -> bool:
        try:
            return self.spec.options.get(name) is True  # type: ignore[attr-defined]
        except ConfigError:
            return False

    def transport_for(self, request: EngineRequest) -> Transport | None:
        interactive: Transport | None = super().transport_for(request)  # type: ignore[misc]
        if interactive is not None or not self.stream_json_enabled(request):
            return interactive
        return StreamJsonTransport(self.result_is_final)

    def result_is_final(self, stdout: str) -> bool:
        """True when the stream so far already ends in a successful, non-silent answer.

        A silent final text waits for the exit: the engine may swap in an
        earlier addressed answer there.
        """
        response = self.parse(stdout, "", 0)  # type: ignore[attr-defined]
        return response.ok and not is_silent(response.body)

    def warm_form(self, cmd: list[str], request: EngineRequest) -> list[str] | None:
        if not self.stream_json_enabled(request) or len(cmd) < 3 or cmd[-2] != "--":
            return None
        return [*cmd[:-2], "--input-format", "stream-json"]

    def start_warm(
        self, request: EngineRequest, argv: list[str], timeout: float, env: Mapping[str, str],
    ) -> WarmProcess:
        """Starts the `warm_form` argv; the prompt follows through the returned process."""
        return StreamJsonRun(argv, str(request.workdir), timeout, env, self.result_is_final, stdin_input=True)

    def can_warm(self, request: EngineRequest) -> bool:
        return self.stream_json_enabled(request) and self._option_on(PREWARM_OPTION)

    def warm_block_reason(self, request: EngineRequest) -> str:
        """Why `can_warm` is false (a MISS_* value), "" when it is true."""
        if cast("Any", self).wants_interactive(request):
            return MISS_INTERACTIVE
        if not self.stream_json_enabled(request):
            return MISS_STREAM_JSON_OFF
        return "" if self._option_on(PREWARM_OPTION) else MISS_PREWARM_OFF
