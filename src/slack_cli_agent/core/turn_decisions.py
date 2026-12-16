"""Small per-turn decisions the request pipeline shares."""

from __future__ import annotations

from ..auth.principal import Principal, TrustLevel
from ..engine.base import EngineResponse
from .channel_kind import is_direct_message_channel


def is_owner_dm_turn(principal: Principal, channel: str) -> bool:
    return principal.trust is TrustLevel.OWNER and is_direct_message_channel(channel)


def turn_token_warning(response: EngineResponse, warn_at: int) -> str:
    """Logged rather than blocking the answer: cutting the turn at a limit
    would lose its answer.
    """
    usage = response.usage
    if warn_at <= 0 or usage is None:
        return ""
    total = (
        int(usage.input_tokens or 0)
        + int(usage.cache_read_tokens or 0)
        + int(usage.cache_creation_tokens or 0)
        + int(usage.output_tokens or 0)
    )
    if total < warn_at:
        return ""
    calls = response.turns if isinstance(response.turns, int) and response.turns > 0 else 1
    return f"턴 토큰 {total} 이 임계 {warn_at} 을 넘었다 (엔진 호출 {calls}회)"
