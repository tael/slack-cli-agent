"""The default-flow and first-response notes, given only on the turns flow_applies picks."""

from __future__ import annotations

import re

from ..guard import plan_agent
from ..guard.plan_start import BRANCH_RULE, SHORT_RULE
from .sections import CompositionContext, PromptSection, flow_applies

#: Slot in flow_note.md where the delegation lines go (flow_delegation_note.md).
FLOW_DELEGATION_SLOT = "FLOW_DELEGATION"

#: Step 3 lines for a turn without subagents. A delegating turn gets
#: flow_delegation_note.md in their place, so the main is never told both to
#: run every branch itself and to hand branches to workers.
FLOW_MAIN_ONLY_LINES = (
    "- 의존이 없는 갈래는 한 응답에서 함께 시작한다. 갈래마다 2단계에서 정한 도구로 부른다\n"
    "- 조회는 병렬로 돌리고 쓰기는 한 흐름에 둔다. 같은 파일에 두 갈래가 쓰지 않게 한다\n"
    "- 갈래는 메인이 도구 호출을 묶어 부른다\n"
)


#: The step 2 line that tells the main not to wait for plan guidance; agent
#: mode swaps it for PLANNER_FIRST_LINE, or appends that line to a state-dir
#: note without it.
NO_WAIT_LINE = (
    "- 시스템이 `[작업 순서]` 안내로 계획을 줄 때가 있다. 안내가 오면 그 갈래대로 진행하고, "
    "안내가 없거나 요청과 맞지 않으면 요청을 따른다. 안내를 기다리지 않는다\n"
)
PLANNER_FIRST_LINE = plan_agent.PLANNER_FIRST_LINE

#: Type lines of the flow note (package or state-dir copy) rewritten from the
#: planner's own definitions, so a copy cannot keep an older meaning of short.
TYPE_LINES = {
    "branch": f"{BRANCH_RULE}. 서로 독립이면 병렬로 실행하고 순서 의존이면 depends_on 으로 잇는다",
    "short": f"{SHORT_RULE}. 바로 답한다",
}
_TYPE_LINE = re.compile(r"^(\s*- (branch|short) :).*$", re.MULTILINE)


def with_type_rules(note: str) -> str:
    return _TYPE_LINE.sub(lambda match: f"{match.group(1)} {TYPE_LINES[match.group(2)]}", note)


_SUBAGENT_NAME = re.compile(r'subagent_type="(\w+)"')


def registered_lines(text: str, workers: tuple[str, ...]) -> str:
    """`text` without the lines that name a subagent outside `workers`.

    The delegation note lists every worker any profile has. A profile with
    fewer must not be told about the rest, or the main calls an agent that
    does not exist and falls back to a general one.
    """
    keep = set(workers)
    return "".join(
        line for line in text.splitlines(keepends=True)
        if all(name in keep for name in _SUBAGENT_NAME.findall(line))
    )


class FlowSection(PromptSection):
    """FLOW_NOTE: analyse, plan, run branches in parallel, refine.

    The note tells the model to follow the plan-steps
    plan the engine makes (guard/plan_start) and plan_gate injects, and hands
    every branch of a request that needs more than one call to Agent(subagent_type="lookup"|"analyst") -- the
    delegation lines (flow_delegation_note.md) only on a turn whose tool list
    has Agent or Task (ctx.delegation). The pipeline turns both hooks on with
    the same flow_applies.
    `enabled` comes from the profile setting `plan_flow`.
    """

    def __init__(self, enabled: bool = True) -> None:
        self._enabled = enabled

    def applies_to(self, ctx: CompositionContext) -> bool:
        return self._enabled and flow_applies(
            ctx.turn_tier, chat=ctx.is_chat, aside=ctx.aside or ctx.watch_check,
        )

    def render(self, ctx: CompositionContext) -> str:
        library = ctx._library_or_raise()
        note = with_type_rules(library.text("FLOW_NOTE"))
        # The slot takes its whole line. A state-dir flow_note.md without the
        # slot keeps its own text.
        lines = (
            library.text("FLOW_DELEGATION_NOTE").rstrip("\n") + "\n"
            if ctx.delegation else FLOW_MAIN_ONLY_LINES
        )
        if ctx.delegation and ctx.workers:
            lines = registered_lines(lines, ctx.workers)
        if ctx.plan_agent:
            if NO_WAIT_LINE in note:
                note = note.replace(NO_WAIT_LINE, PLANNER_FIRST_LINE)
            else:
                note = note.rstrip("\n") + "\n" + PLANNER_FIRST_LINE
        return note.replace(f"<<{FLOW_DELEGATION_SLOT}>>\n", lines)


class MainAckSection(PromptSection):
    """MAIN_ACK_NOTE: write a one-line `ACK:` sentence before the first tool call.

    Given only on a turn whose ack watcher reads that line, so the model never spends the
    extra first-call delay on a sentence nobody posts.
    """

    def __init__(self, enabled: bool = False) -> None:
        self._enabled = enabled

    def applies_to(self, ctx: CompositionContext) -> bool:
        return self._enabled and ctx.main_ack

    def render(self, ctx: CompositionContext) -> str:
        return ctx._library_or_raise().text("MAIN_ACK_NOTE")
