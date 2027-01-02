"""The default-flow and first-response notes, given only on the turns flow_applies picks."""

from __future__ import annotations

import re

from ..guard import main_direct
from ..guard.pretool import agent_cap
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


#: Flags that repeat the bundled engine/curl/.curlrc, which reaches only the bot's own host.
REMOTE_CURL_FLAGS = "--connect-timeout 10 --speed-limit 1 --speed-time 10 --retry 3"
REMOTE_CURL_RULE = (
    "ssh 로 들어간 원격 장비나 컨테이너 안의 curl 은 전송이 멈춰도 스스로 끊지 않는다. "
    f"거기서 파일을 받을 때는 `{REMOTE_CURL_FLAGS}` 를 붙인다"
)

#: Step 3 lines of a single-loop turn (guard/main_direct), followed by the
#: worker list of flow_delegation_note.md.
FLOW_MAIN_DIRECT_LINES = (
    "- 의존이 없는 조회는 첫 응답에 전부 묶어 메인이 직접 부른다. Read, Grep, Glob, 조회용 Bash, 웹과 MCP 조회가 "
    "여기에 든다. 원천이 셋이면 한 응답에 도구 호출 셋 이상을 함께 낸다. "
    "한 원천을 다 본 뒤 다음 원천으로 넘어가지 않는다\n"
    "- 앞 결과가 있어야 정해지는 조회만 다음 응답으로 미룬다. 요청을 채울 만큼 나오면 바로 답한다\n"
    "- 명령 몇 번으로 끝나는 쓰기와 실행도 메인이 직접 한다. "
    "작업자는 오래 걸리거나 읽을 것이 많은 일에만 부른다\n"
    "- 쓰기가 든 Bash 나 반복문·curl·yt-dlp·python3 로 외부를 조회하는 Bash 는 같은 응답에 작업자와 함께 내도 "
    "동시에 돌지 않고 앞 호출이 끝나야 시작한다. "
    "작업자와 함께 돌릴 오래 걸리는 명령은 작업자에게 맡겨 다른 작업자와 함께 띄운다\n"
    "- 큰 파일 다운로드, VM·이미지 생성, 저장소 전체 검사, 봇이나 모델을 실제로 호출하는 시험처럼 "
    "3분을 넘길 수 있고 끝나는 때를 모르는 명령은 전경에서 기다리지 않는다. "
    "요청에 백그라운드 명령 블록이 있으면 그 블록으로 돌리고 WATCH 로 결과를 확인한다\n"
    "- 배포·재기동·마이그레이션처럼 중간에 끊기면 일부만 반영되는 명령에는 `timeout` 을 씌우지 않는다. "
    "남은 시간 안에 못 끝낼 수 있으면 같은 백그라운드 명령 블록으로 돌린다\n"
    f"- {REMOTE_CURL_RULE}\n"
    "- 패치 스크립트, 시험, 긴 문서 같은 파일 내용은 Bash heredoc 에 담지 않고 Write 로 저장한 뒤 Bash 로 실행만 한다. "
    "가드는 명령의 한 구절만 걸려도 명령 전체를 거부하므로 그 안에 쓴 내용이 함께 버려진다\n"
    f"- 도구 호출은 늦어도 요청을 받고 {agent_cap.DEEP_CAPS.elapsed_sec}초가 지나면 거부되고, "
    "그때까지 작성한 호출 내용은 버려진다. 파일 여러 개를 새로 쓰는 일은 몇 개씩 나눠 호출해 앞부분부터 저장한다\n"
    "- 파일을 쓰는 호출은 시험·빌드 같은 긴 명령보다 먼저 낸다. 같은 응답에서 긴 명령 뒤에 두면 "
    "그 명령이 끝나야 쓰기가 시작되고, 그 사이 상한이 지나면 쓴 내용이 버려진다\n"
    "- 고치는 명령과 그 결과를 검사하는 명령은 `;` 대신 `&&` 로 이어 앞이 실패하면 검사가 돌지 않게 한다. "
    "코드 작업을 맡기는 작업자 지시문에도 이 순서를 적는다\n"
    "- 답 본문은 항목별 핵심만 적고 전체 1,000자 이내로 쓴다. 요청한 항목은 빠뜨리지 않는다. "
    "증빙·교차 확인 줄과 표식은 상한에서 뺀다. 사용자가 분량을 지정하거나 상세를 요청하면 그쪽을 따른다\n"
    "- 완료했다·종결했다고 쓰는 답은 첫 답부터 끝에 '증빙 : ' 줄과 '교차 확인 : ' 줄(다른 경로로 다시 본 결과)을 "
    "둘 다 쓴다. 증빙에는 스크린샷 경로나 슬랙 파일 id, 로그 경로, 백틱으로 감싼 명령과 출력, https URL, PR 링크, "
    "'재조회'라는 말과 그 값 중 하나 이상을 담는다. 이 턴의 도구 결과에 실제로 있는 근거만 쓴다. "
    "근거가 없으면 완료 표현을 쓰지 않고 미확인으로 적는다\n"
    "- 조회는 병렬로 돌리고 쓰기는 한 흐름에 둔다. 같은 파일에 두 갈래가 쓰지 않게 한다\n"
    "- 작업자 지시문에는 target:, stop_condition:, output_format: 세 줄과 목표, 금지 조건을 적는다. "
    "서로 독립인 작업자는 한 응답에 함께 띄우고 `run_in_background` 는 false 로 둔다\n"
    "- REPL 스크립트에서 부른 작업자는 백그라운드로 남지 않는다. 스크립트가 먼저 끝나도 작업자가 모두 끝나야 "
    "REPL 이 돌아오고, `await` 하지 않은 보고는 버려진다. 작업자를 `await` 해 보고를 출력하고, "
    "그동안 메인이 할 일은 같은 스크립트에서 함께 돌린다\n"
    "- 작업자 고르기\n"
)
#: Rules every flow turn gets, whatever its delegation. tools/turn_conduct.py and
#: tools/turn_prep.py measure them; tools/answer_cases.jsonl holds a case for each one an answer shows.
WORK_ORDER_NOTE = (
    "\n\n착수와 순서\n"
    "- 저장소나 서비스를 고치거나 리뷰하거나 외부 모델에 맡기기 전에 원격의 현재 상태(`git fetch` 뒤의 main, 최근 PR, "
    "라이브 URL)를 한 번 조회한다. 스레드에 적힌 상태는 다른 스레드의 작업으로 바뀌었을 수 있다. "
    "맡길 때는 조회한 현재 상태를 지시문에 적는다\n"
    "- 요청에 경로, ID, 요건이 이미 있으면 기억, 전체 대화 기록, 다른 작업 폴더를 탐색하지 않고 준비 3~5단계 안에 "
    "첫 실질 행동(게시, 수정, 진단 명령)을 시작한다. 키워드가 분명하면 대상 파일과 심볼을 지정한 조회를 "
    "한 응답에 묶어 한 번에 끝낸다. 삭제·발송·결제 전 확인과 원격 현재 상태 조회는 줄이지 않는다\n"
    "- 같은 대상의 후속 요청이 앞 결과를 입력으로 쓰면(초안, 외부 피드백, 리뷰) 동시에 시작하지 않는다. "
    "앞 단계의 결과를 다음 단계 지시문에 넣어 차례로 하고 한 번에 보고한다. 순서와 의존은 스스로 정한다\n"
    "- 3분 넘게 걸릴 일은 첫 조회를 마치면 완료 예정 시각을 `ETA HH:MM` 으로 먼저 쓴다. "
    "시각 없이 나중에 알리겠다고만 쓰지 않는다\n"
    "- 사이트가 막히거나 일괄 조회가 실패하면 웹 검색, 공식 원문, 다른 검색어 중 하나 이상으로 다시 찾는다. "
    "그래도 없을 때만 시도한 경로와 결과를 적어 한계를 알린다. 조회를 사용자에게 넘기지 않는다\n"
    "- 사람에게 브라우저 탭·창에서 할 일을 요청하는 답은 누를 수 있는 직통 URL, 계정, 누를 버튼 하나를 적는다. "
    "열어 뒀다는 말은 답 직전에 그 탭이 화면에 있는지 따로 조회해 확인했을 때만 쓴다\n"
    "- 로그인에 비밀번호나 인증 코드만 있으면 되고 프로필의 `secure_input` 이 켜져 있으면, 그 장비의 화면에서 "
    "로그인해 달라고 하지 않고 `slack-cli-agent secure-input` 버튼을 올려 받은 값으로 직접 로그인한다. "
    "버튼은 긴 명령보다 먼저 올린다. "
    "요청한 사람은 그 장비 앞에 없을 수 있다\n"
    "- 변경·실행을 맡으면 착수할 때 무엇이 확인되면 끝인지 한 줄로 정한다. 보고 첫 줄은 그 결과의 달성 여부로 쓰고, "
    "미완료면 남은 병목을 붙인다. 이어서 증빙과 다음 액션을 쓰고, 처리한 일은 맨 아래에 줄인다\n"
    "- 지침 문서를 추가한 것만으로 완료라고 쓰지 않는다. "
    "실제 경로 시험 1회나 자동 검증까지 하고, 못 했으면 미완료로 쓴다\n"
)
_WORKER_LINE = re.compile(r'^\s+- .*subagent_type="\w+"')

#: The one definition of the request types.
BRANCH_RULE = "답에 필요한 조회나 작업 단위가 하나 이상이다"
SHORT_RULE = (
    "도구 없이 답할 수 있는 요청이다. "
    "답의 재료가 요청 문장, 지금 보이는 대화, 시스템 프롬프트의 고정 지식에 모두 있어야 한다. "
    "그 밖의 사실이 필요하거나, 값이 시간에 따라 바뀌거나(현재 상태·일정·날씨), 바꾸거나 보내거나 실행해야 하거나, "
    "봇 자신의 내부 용어·설정·파일을 묻는데 그 정의가 컨텍스트에 없으면 short 가 아니다. "
    "지시어(그게, 그거, 번호)는 직전 봇 메시지에서 대상을 먼저 찾는다. 확신이 없으면 short 가 아니다"
)
#: Type lines of the flow note (package or state-dir copy) rewritten from
#: these definitions, so a copy cannot keep an older meaning of short.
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


def single_loop_lines(delegation_note: str) -> str:
    """The single-loop step 3: its own rules, then the note's one-line worker entries."""
    workers = [line for line in delegation_note.splitlines() if _WORKER_LINE.match(line)]
    return FLOW_MAIN_DIRECT_LINES + "".join(f"{line}\n" for line in workers)


class FlowSection(PromptSection):
    """FLOW_NOTE: analyse, plan, run branches in parallel, refine.

    The delegation lines (flow_delegation_note.md) are given only on a turn whose
    tool list has Agent or Task (ctx.delegation).
    `enabled` comes from the profile setting `plan_flow`, `main_direct` from `main_direct_reads`.
    """

    def __init__(self, enabled: bool = True, *, main_direct: bool = False) -> None:
        self._enabled = enabled
        self._main_direct = main_direct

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
        if main_direct.applies(self._main_direct, ctx.turn_tier, ctx.delegation):
            lines = single_loop_lines(lines)
        if ctx.delegation and ctx.workers:
            lines = registered_lines(lines, ctx.workers)
        return note.replace(f"<<{FLOW_DELEGATION_SLOT}>>\n", lines)


class WorkOrderSection(FlowSection):
    """WORK_ORDER_NOTE, on the turns that get the flow note."""

    def render(self, ctx: CompositionContext) -> str:
        return WORK_ORDER_NOTE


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
    "- 계획을 새로 세우지 않는다.\n"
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
