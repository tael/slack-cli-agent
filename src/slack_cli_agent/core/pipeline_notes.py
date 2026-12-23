"""Request-shaping helpers shared by RequestPipeline and its warm stage."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace

from ..auth.principal import Principal
from ..auth.tools import SKILL_TOOL
from ..engine.base import Engine, EngineRequest
from ..engine.capability import EngineCapabilities, ExecutionIsolation
from ..engine.tool_selection import ToolSelection
from ..prompt.sections import TIER_NOTES, CompositionContext, TurnTierSection

log = logging.getLogger(__name__)


def turn_reach(engine: Engine, request: EngineRequest) -> tuple[bool, tuple[str, ...]]:
    """(reads_only, acting tool names) for the tier note.

    From the request, not the tier: codex runs every non-owner turn under a
    read-only sandbox with MCP calls closed (codex._non_owner_reads_only), and
    a READ turn can still carry a scoped user_tools grant such as
    Bash(ops_ctl.sh:*). Skill grants are left out: they run no command
    (codex._is_skill_grant).
    """
    try:
        isolation = engine.capabilities_for(request).execution_isolation
    except Exception:
        # The runner raises the same error on the run itself; the note is not
        # where it surfaces.
        log.warning("권한 등급 고지용 실행 보장을 읽지 못했다", exc_info=True)
        isolation = None
    return reach_under(request.tools, isolation)


def reach_under(
    tools: ToolSelection, isolation: ExecutionIsolation | None,
) -> tuple[bool, tuple[str, ...]]:
    if not tools.can_act or isolation is ExecutionIsolation.READONLY_SANDBOX:
        return True, ()
    acting = tuple(
        name for name in tools.names
        if not tools.reads(name) and name != SKILL_TOOL and not name.startswith(f"{SKILL_TOOL}(")
    )
    if tools.names and not acting:
        return True, ()
    return False, acting


def tier_note_retarget(
    principal: Principal, tier: str, delegation: bool = False, main_direct: bool = False,
) -> Callable[[EngineRequest, EngineCapabilities], EngineRequest]:
    """Rewrites the tier note for the engine that actually runs the request.

    The note is composed before run() from the engine the switch state points
    at, and the fallback engine is always the other kind, so a mid-turn switch
    or a recovery probe can run one engine on a note written for the other.
    A request carries only two possible notes, read-only or its acting tools,
    so whichever is not the running engine's is replaced by the one that is.
    """
    section = TurnTierSection(main_direct)

    def note(reach: tuple[bool, tuple[str, ...]]) -> str:
        return section.render(CompositionContext(
            principal=principal, turn_tier=tier,
            turn_reads_only=reach[0], turn_acting_tools=reach[1], delegation=delegation,
        ))

    def retarget(request: EngineRequest, capabilities: EngineCapabilities) -> EngineRequest:
        if tier not in TIER_NOTES:
            return request
        wanted = reach_under(request.tools, capabilities.execution_isolation)
        others = {reach_under(request.tools, None), (True, ())} - {wanted}
        # The note rides the user prompt's header on a request composed with one.
        texts = [request.system_prompt, request.prompt]
        for other in others:
            texts = [text.replace(note(other), note(wanted)) for text in texts]
        return request if texts == [request.system_prompt, request.prompt] else replace(
            request, system_prompt=texts[0], prompt=texts[1])

    return retarget


THRESHOLD_RESET_NOTE = (
    "[이전 세션의 컨텍스트가 커져 새 세션으로 이어 갑니다. 아래 스레드 기록이 "
    "지금까지의 대화이고, 앞선 답도 그 안에 있습니다.]"
)
SYSTEM_PROMPT_RESET_NOTE = (
    "[지침이 바뀌어 새 세션으로 이어 갑니다. 아래 스레드 기록이 지금까지의 "
    "대화이고, 앞선 답도 그 안에 있습니다. 앞선 답은 바뀌기 전 지침으로 쓴 것이니 "
    "이번 답은 지금 지침을 따릅니다.]"
)


def with_request_header(header: str, prompt: str) -> str:
    """The user prompt with this request's values in front, or as is when
    there are none (RequestPipeline._compose_system_prompt)."""
    return f"{header}\n\n{prompt}" if header else prompt
