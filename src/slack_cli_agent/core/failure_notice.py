# The reason string itself never reaches the channel: `str(exc)` is an arbitrary
# message that can carry a path, a query or a credential, and a channel has readers
# other than the owner. The class decides the wording, the log keeps the detail.

from __future__ import annotations

from .errors import ConfigError

_FAILED = "요청을 처리하지 못했습니다."
_CONFIG = "봇 설정이 잘못돼 이 요청을 처리하지 못했습니다. 관리자가 설정을 고치고 재기동해야 합니다."
_SOURCE_CHANGED = "기동한 뒤 설치물이 바뀌었습니다. 재기동이 필요합니다."


def failure_notice(exc: BaseException, *, ts: str, source_changed: bool) -> str:
    """What the asker is told when a request failed inside the bot."""
    lines = [_CONFIG if isinstance(exc, ConfigError) else _FAILED]
    if source_changed:
        lines.append(_SOURCE_CHANGED)
    lines.append(f"요청 식별자 : {ts}")
    return "\n".join(lines)
