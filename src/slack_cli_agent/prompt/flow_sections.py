"""The default-flow and first-response notes, given only on the turns flow_applies picks."""

from __future__ import annotations

import re

from ..guard import plan_agent
from ..guard.plan_start import BRANCH_RULE, SHORT_RULE
from .sections import CompositionContext, PromptSection, flow_applies
from .turn_reach import SingleLoopAware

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


#: Step 3 lines of a single-loop turn (guard/main_direct), followed by the
#: worker list of flow_delegation_note.md.
_DIRECT_LOOKUPS = (
    "- 의존이 없는 조회는 첫 응답에 전부 묶어 메인이 직접 부른다. Read, Grep, Glob, 조회용 Bash, 웹과 MCP 조회가 "
    "여기에 든다. 원천이 셋이면 한 응답에 도구 호출 셋 이상을 함께 낸다. "
    "한 원천을 다 본 뒤 다음 원천으로 넘어가지 않는다\n"
    "- 앞 결과가 있어야 정해지는 조회만 다음 응답으로 미룬다. 요청을 채울 만큼 나오면 바로 답한다\n"
    "- 작업자는 읽을 파일이 많거나 오래 걸리는 조사, 쓰기, 커밋·푸시처럼 실행이 필요한 일에만 부른다. "
    "명령 몇 번으로 끝나는 조회는 맡기지 않는다\n"
)
#: The same rules on a lean turn (SingleLoopAware.lean), where PARALLEL_TOOL_CALLS_NOTE is left out too.
_DIRECT_LOOKUPS_LEAN = (
    "- 의존이 없는 조회(Read, Grep, Glob, 조회용 Bash, 웹, MCP)는 첫 응답에 전부 묶어 메인이 직접 부른다. "
    "원천이 셋이면 한 응답에 도구 호출 셋 이상을 낸다\n"
    "- 앞 결과가 있어야 정해지는 조회만 다음 응답으로 미룬다. 요청을 채울 만큼 나오면 바로 답한다\n"
    "- 작업자는 파일이 많거나 오래 걸리는 조사, 쓰기, 커밋·푸시처럼 실행이 필요한 일에만 부른다\n"
)
_DIRECT_RULES = (
    "- 답 본문은 항목별 핵심만 적고 전체 1,000자 이내로 쓴다. 요청한 항목은 빠뜨리지 않는다. "
    "증빙·교차 확인 줄과 표식은 상한에서 뺀다. 사용자가 분량을 지정하거나 상세를 요청하면 그쪽을 따른다\n"
    "- 완료했다·종결했다고 쓰는 답은 첫 답부터 끝에 '증빙 : ' 줄과 '교차 확인 : ' 줄(다른 경로로 다시 본 결과)을 "
    "둘 다 쓴다. 증빙에는 스크린샷 경로나 슬랙 파일 id, 로그 경로, 백틱으로 감싼 명령과 출력, https URL, PR 링크, "
    "'재조회'라는 말과 그 값 중 하나 이상을 담는다. 이 턴의 도구 결과에 실제로 있는 근거만 쓴다. "
    "근거가 없으면 완료 표현을 쓰지 않고 미확인으로 적는다\n"
    "- 조회는 병렬로 돌리고 쓰기는 한 흐름에 둔다. 같은 파일에 두 갈래가 쓰지 않게 한다\n"
    "- 작업자 지시문에는 target:, stop_condition:, output_format: 세 줄과 목표, 금지 조건을 적는다. "
    "서로 독립인 작업자는 한 응답에 함께 띄우고 `run_in_background` 는 false 로 둔다\n"
    "- 작업자 고르기\n"
)
FLOW_MAIN_DIRECT_LINES = _DIRECT_LOOKUPS + _DIRECT_RULES
FLOW_MAIN_DIRECT_LINES_LEAN = _DIRECT_LOOKUPS_LEAN + _DIRECT_RULES
_WORKER_LINE = re.compile(r'^\s+- .*subagent_type="\w+"')

#: Slot in flow_note.md for PLANNER_FIRST_LINE; a state-dir copy without it gets the line appended.
PLANNER_SLOT = "PLANNER_FIRST"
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


def single_loop_lines(delegation_note: str, *, lean: bool = False) -> str:
    """The single-loop step 3: its own rules, then the note's one-line worker entries."""
    workers = [line for line in delegation_note.splitlines() if _WORKER_LINE.match(line)]
    rules = FLOW_MAIN_DIRECT_LINES_LEAN if lean else FLOW_MAIN_DIRECT_LINES
    return rules + "".join(f"{line}\n" for line in workers)


class FlowSection(SingleLoopAware, PromptSection):
    """FLOW_NOTE: analyse, plan, run branches in parallel, refine.

    The note tells the model to follow the plan the planner subagent makes
    (guard/plan_agent) and plan_gate injects, and hands
    every branch of a request that needs more than one call to Agent(subagent_type="lookup"|"analyst") -- the
    delegation lines (flow_delegation_note.md) only on a turn whose tool list
    has Agent or Task (ctx.delegation). The pipeline turns both hooks on with
    the same flow_applies.
    `enabled` comes from the profile setting `plan_flow`, `main_direct` from `main_direct_reads`.
    """

    def __init__(self, enabled: bool = True, *, main_direct: bool = False) -> None:
        super().__init__(main_direct)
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
        if self.single_loop(ctx):
            lines = single_loop_lines(lines, lean=self.lean(ctx))
        if ctx.delegation and ctx.workers:
            lines = registered_lines(lines, ctx.workers)
        slot = f"<<{PLANNER_SLOT}>>\n"
        if not ctx.plan_agent:
            note = note.replace(slot, "")
        elif slot in note:
            note = note.replace(slot, PLANNER_FIRST_LINE)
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


#: What a resumed auto-resume turn is told: no new plan, no repeated delegation.
CONTINUATION_NOTE = (
    "\n\n이번 턴은 직전 턴이 남긴 일을 이어받는 자동 이어받기 턴이다.\n"
    "- 계획을 새로 세우지 않는다. planner 를 부르지 않는다\n"
    "- 직전 턴에서 이미 끝난 조회·위임 결과는 이 대화 위에 있다. "
    "같은 작업자나 같은 조회를 다시 시작하지 않고 그 결과를 그대로 쓴다\n"
    "- 남은 일은 직전 답이 미룬 항목과 아직 끝나지 않은 갈래다. 하나도 빠뜨리지 않고 그것만 한다\n"
    "- 답에는 이번에 끝낸 남은 일의 결과를 쓴다. 직전 답으로 이미 게시한 내용은 되풀이하지 않는다. "
    "게시하지 못한 앞 결과가 있으면 함께 쓴다\n"
)


class ContinuationSection(PromptSection):
    """CONTINUATION_NOTE, given only on an auto-resume turn."""

    def applies_to(self, ctx: CompositionContext) -> bool:
        return ctx.continuation

    def render(self, ctx: CompositionContext) -> str:
        return CONTINUATION_NOTE
