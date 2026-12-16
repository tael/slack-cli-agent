"""The TURN_ID every engine call carries."""

from __future__ import annotations

import dataclasses

from .base import EngineRequest

#: TURN_ID for a call made outside a Slack turn, which
#: restart.ApplyRequest reads as no turn.
UNKNOWN_TURN_ID = "unknown"


def with_default_turn_id(request: EngineRequest) -> EngineRequest:
    """Give a request without a turn key one, so helper wrappers and MCP
    servers still record which call ran them.

    Watch, review and learning calls build their EngineRequest without the
    pipeline's TURN_ID; their audit rows then read the same empty turn as a
    person's terminal call. The request_id (watch-<id>-<run_id> and the like)
    names the call; "unknown" is left for a request with none. A caller's own
    TURN_ID or turn_context turn_id is never replaced."""
    turn = request.engine_env.get("TURN_ID") or request.turn_context.get("turn_id")
    if not turn:
        turn = request.request_id or UNKNOWN_TURN_ID
    engine_env = request.engine_env
    turn_context = request.turn_context
    if not engine_env.get("TURN_ID"):
        engine_env = {**engine_env, "TURN_ID": turn}
    if not turn_context.get("turn_id"):
        turn_context = {**turn_context, "turn_id": turn}
    return dataclasses.replace(request, engine_env=engine_env, turn_context=turn_context)
