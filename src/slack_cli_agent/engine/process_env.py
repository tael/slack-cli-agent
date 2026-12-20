"""Hook for env that must reach the engine process but never its command line."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from .mcp_credentials import isolated_mcp_servers

if TYPE_CHECKING:
    from ..config.profile import McpServerSpec, Profile
    from ..config.settings import RuntimeSettings
    from .base import EngineRequest


class ProcessEnvMixin:
    profile: Profile
    settings: RuntimeSettings

    def process_env(self, request: EngineRequest) -> dict[str, str]:
        """Env added after the environment policy, for secrets an engine would
        otherwise put in argv, where every process on the host can read them."""
        return {}

    def spawn_mcp_servers(self) -> Mapping[str, McpServerSpec]:
        """The MCP servers an engine writes into its config for this host.

        Under `engine_run_as` the servers run as that user, so a credentials
        path is replaced by a copy it can read (engine/mcp_credentials.py).
        Every engine builds its MCP config from this, never from the profile.
        """
        return isolated_mcp_servers(self.profile, self.settings.engine_run_as)
