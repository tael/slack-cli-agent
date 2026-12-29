"""What a request needs to keep its conversation when the engine under it changes."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .base import EngineRequest


@dataclass(frozen=True)
class SessionCarry:
    #: Engine that issued the request's `session_id`. FallbackEngine resumes a
    #: session only on that engine. Empty means the caller did not say.
    engine: str = ""
    #: Composes the request anew for a new session with the whole conversation.
    #: It returns the request unchanged when it cannot, e.g. after the prompt
    #: was replaced.
    rebuild: Callable[[EngineRequest], EngineRequest] | None = field(default=None, compare=False, repr=False)

    def restart(self, request: EngineRequest) -> EngineRequest:
        """`request` rebuilt for a new session, if it was going to resume one."""
        if not request.resume or self.rebuild is None:
            return request
        return self.rebuild(request)
