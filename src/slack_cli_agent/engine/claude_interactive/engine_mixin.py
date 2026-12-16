"""The ClaudeEngine side of the interactive owner-DM turn: when it applies and which transport runs it."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from slack_cli_agent.engine.dm_session import dm_session_enabled

if TYPE_CHECKING:
    from slack_cli_agent.engine.base import EngineRequest
    from slack_cli_agent.engine.transport import Transport


class InteractiveTurnMixin:
    """Needs `name` and `profile` from the engine it is mixed into."""

    def wants_interactive(self, request: EngineRequest) -> bool:
        return self.runs_interactive(request.interactive_session)

    def runs_interactive(self, interactive_session: bool) -> bool:
        """Whether a turn flagged `interactive_session` runs on the interactive
        transport; also asked before the request exists, for the session fingerprint."""
        primary = self.profile.primary_engine  # type: ignore[attr-defined]
        return bool(
            interactive_session
            and self.name == "claude"  # type: ignore[attr-defined]
            and primary.type == self.name  # type: ignore[attr-defined]
            and dm_session_enabled(primary.options, self.profile.name)  # type: ignore[attr-defined]
        )

    def transport_for(self, request: EngineRequest) -> Transport | None:
        if not self.wants_interactive(request):
            return None
        from slack_cli_agent.engine.claude_interactive.transport import InteractiveTransport

        return InteractiveTransport(shim_python=sys.executable)
