"""The ClaudeEngine side of stream-json output: the profile option, the command flags and the early-return check."""

from __future__ import annotations

from typing import TYPE_CHECKING

from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.stream_json import StreamJsonTransport
from slack_cli_agent.prompt.sections import is_silent

if TYPE_CHECKING:
    from slack_cli_agent.engine.base import EngineRequest
    from slack_cli_agent.engine.transport import Transport

STREAM_JSON_OPTION = "stream_json"


class StreamJsonTurnMixin:
    """Needs `spec`, `parse`, `wants_interactive` and the interactive mixin's `transport_for`."""

    def output_format_args(self, request: EngineRequest) -> list[str]:
        if self.stream_json_enabled(request):
            return ["--output-format", "stream-json", "--verbose"]
        return ["--output-format", "json"]

    def stream_json_enabled(self, request: EngineRequest) -> bool:
        """The profile option is exactly true and the turn runs as -p, which is the only mode that reads it."""
        try:
            options = self.spec.options  # type: ignore[attr-defined]
        except ConfigError:
            return False
        return options.get(STREAM_JSON_OPTION) is True and not self.wants_interactive(request)  # type: ignore[attr-defined]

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
