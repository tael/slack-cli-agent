"""The reach sentence of the turn tier note, worded for the tools the turn holds."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from ..guard import main_direct

if TYPE_CHECKING:
    from .sections import CompositionContext

#: Acting tools named in the note. The rest is cut with a count: an owner turn
#: holds dozens and the note is resent every turn.
ACTING_TOOLS_SHOWN = 8

_READS_ONLY = "파일 쓰기, 쓰기 명령, 외부 쓰기는 이 턴 권한 밖이다"
#: main_direct_guard refuses every tool but Agent and Task on a delegation turn.
_AGENT_ONLY = "메인은 Agent 만 부른다"
#: A single-loop turn (guard/main_direct): lookups are the main's own, the rest is not.
_LOOKUPS_DIRECT = "조회는 메인이 직접, 독립 조회는 한 응답에 묶어 부른다"
_HAND_OFF = "메인은 맞는 작업자에게 Agent 로 맡긴다"


class SingleLoopAware:
    """A section whose text differs when the main runs its own lookups (settings.main_direct_reads)."""

    def __init__(self, main_direct: bool = False) -> None:
        self._main_direct = main_direct

    def single_loop(self, ctx: CompositionContext) -> bool:
        return main_direct.applies(self._main_direct, ctx.turn_tier, ctx.delegation)

    def lean(self, ctx: CompositionContext) -> bool:
        """A single-loop turn that names no planner: rules another section states are said once."""
        return self.single_loop(ctx) and not ctx.plan_agent


def reach_note(reads_only: bool, names: Sequence[str], delegation: bool, direct: bool = False) -> str:
    if delegation and direct:
        return _single_loop_note(reads_only, names)
    if reads_only:
        if delegation:
            return f"{_AGENT_ONLY}. 이 턴은 조회만 하므로 조회는 작업자에게 맡긴다. {_READS_ONLY}"
        return f"이 턴은 조회만 한다. {_READS_ONLY}"
    if not names:
        if delegation:
            return f"{_AGENT_ONLY}. 실행은 작업자가 쓰는 도구로 하고, {_HAND_OFF}"
        return "이 턴에 붙은 실행 도구를 쓴다"
    shown = ", ".join(names[:ACTING_TOOLS_SHOWN])
    rest = len(names) - ACTING_TOOLS_SHOWN
    more = f" 외 {rest}개" if rest > 0 else ""
    outside = "그 밖의 실행은 이 턴 권한 밖이다"
    if delegation:
        return f"{_AGENT_ONLY}. 아래 도구는 작업자가 쓰는 도구다: {shown}{more}. {_HAND_OFF}. {outside}"
    return f"이 턴에 붙은 실행 도구는 {shown}{more} 이다. {outside}"


def _single_loop_note(reads_only: bool, names: Sequence[str]) -> str:
    if reads_only:
        return f"{_LOOKUPS_DIRECT}. {_READS_ONLY}"
    if not names:
        return f"{_LOOKUPS_DIRECT}. 쓰기와 실행은 맞는 작업자에게 Agent 로 맡긴다"
    shown = ", ".join(names[:ACTING_TOOLS_SHOWN])
    rest = len(names) - ACTING_TOOLS_SHOWN
    more = f" 외 {rest}개" if rest > 0 else ""
    return (
        f"{_LOOKUPS_DIRECT}. 쓰기와 실행은 맞는 작업자에게 Agent 로 맡긴다. "
        f"이 턴의 실행 도구: {shown}{more}. 그 밖의 실행은 이 턴 권한 밖이다"
    )
