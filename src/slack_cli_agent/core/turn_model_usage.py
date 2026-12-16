"""The per-model usage table of a turn."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ..engine.base import EngineResponse, ModelUsage


@dataclass(frozen=True)
class TurnModelUsage:
    table: Mapping[str, ModelUsage]
    #: The session of the call that reported the table, when it said.
    session_id: str


def turn_model_usage(turn_calls: Sequence[EngineResponse]) -> TurnModelUsage | None:
    """The per-model table that covers every engine call of this turn.

    Reruns (late addendum, guard rewrite, render recovery) resume the same
    session, and the table is session-cumulative, so the last call that
    carries one already holds the earlier calls' tokens. Recording the first
    call's table would leave the reruns -- often an advisor call among them --
    out of the request row.
    """
    for response in reversed(turn_calls):
        if response.model_usage:
            return TurnModelUsage(response.model_usage, response.session_id or "")
    return None
