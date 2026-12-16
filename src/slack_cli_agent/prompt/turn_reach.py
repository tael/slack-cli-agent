"""The reach sentence of the turn tier note, worded for the tools the turn holds."""

from __future__ import annotations

from collections.abc import Sequence

#: Acting tools named in the note. The rest is cut with a count: an owner turn
#: holds dozens and the note is resent every turn.
ACTING_TOOLS_SHOWN = 8

_READS_ONLY = "파일 쓰기, 쓰기 명령, 외부 쓰기는 이 턴 권한 밖이다"
#: main_direct_guard refuses every tool but Agent and Task on a delegation turn.
_AGENT_ONLY = "위임 턴이라 메인이 직접 부를 수 있는 도구는 Agent 뿐이다"
_HAND_OFF = "메인은 맞는 작업자에게 Agent 로 맡긴다"


def reach_note(reads_only: bool, names: Sequence[str], delegation: bool) -> str:
    if reads_only:
        if delegation:
            return f"{_AGENT_ONLY}. 이 턴은 조회만 하므로 조회는 작업자에게 맡긴다. {_READS_ONLY}"
        return f"이 턴은 조회만 한다. {_READS_ONLY}"
    if not names:
        if delegation:
            return f"{_AGENT_ONLY}. 이 턴에 붙은 실행 도구는 작업자가 쓰고, {_HAND_OFF}"
        return "이 턴에 붙은 실행 도구를 쓴다"
    shown = ", ".join(names[:ACTING_TOOLS_SHOWN])
    rest = len(names) - ACTING_TOOLS_SHOWN
    more = f" 외 {rest}개" if rest > 0 else ""
    outside = "그 밖의 실행은 이 턴 권한 밖이다"
    if delegation:
        return f"{_AGENT_ONLY}. 이 턴에 붙은 실행 도구({shown}{more})는 작업자가 쓰고, {_HAND_OFF}. {outside}"
    return f"이 턴에 붙은 실행 도구는 {shown}{more} 이다. {outside}"
