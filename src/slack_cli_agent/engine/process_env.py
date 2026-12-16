"""Hook for env that must reach the engine process but never its command line."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .base import EngineRequest


class ProcessEnvMixin:
    def process_env(self, request: EngineRequest) -> dict[str, str]:
        """Env added after the environment policy, for secrets an engine would
        otherwise put in argv, where every process on the host can read them."""
        return {}
