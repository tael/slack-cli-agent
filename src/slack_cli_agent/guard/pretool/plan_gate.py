"""PreToolUse hook: inject the engine's plan once, never deny.

The planner subagent's result (guard/posttool/plan_agent_result) settles
``<transcript>.plan.json``. On the first tool call after that plan is ready
this hook adds it as ``additionalContext``, once per request. Short plans and failed plans inject nothing, except with
SCA_PLAN_INTAKE_INJECT a short plan carrying checks or expected_output.

On only where the engine set PLAN_GATE (core/pipeline._plan_gate_env, the
same flow_applies as FlowSection). Absent, empty or <= 0 means off. A
worker's (Agent subagent's) calls are skipped: the plan is the main's.

The delegation line and each branch's delegation field are shown only where the
engine set AGENT_DELEGATION (the turn's tool list has Agent or Task, so the
profile's subagents exist). Absent means no delegation text: a turn without
the tool must not be told to call it.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NamedTuple

try:
    from slack_cli_agent.guard import hookkit, lite_change
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, lite_change

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "plan_gate"

#: Set by the pipeline on a turn the flow applies to; any value > 0 is on.
PLAN_GATE_ENV = "PLAN_GATE"

#: Set when this turn's tool list has Agent or Task.
AGENT_DELEGATION_ENV = "AGENT_DELEGATION"
#: Same as config.default_agents.HANDOFF_NAME; hooks do not import the config package.
HANDOFF_NAME = "handoff"
#: Workers that search wide unless the brief bounds them (see brief_guard).
INVESTIGATING_WORKERS = frozenset({"probe", "analyst", "lookup"})
INVESTIGATION_LIMIT = "조회: 범위의 파일 경로(알면 :줄 범위)나 검색어만 읽고, 반환 항목을 찾으면 멈춘다. 조회 5회 이내"
#: Same as plan_start.SKILLS_ENV: the skills the planner was offered as sources.
SKILLS_ENV = "SCA_PLAN_SKILLS"
#: Same as plan_start.GUIDANCE_ENV: the `when:` guidance documents this turn carries.
GUIDANCE_ENV = "SCA_TURN_GUIDANCE"
#: JSON list of the bot's skill names, set by the pipeline on every delegating turn.
SKILL_NAMES_ENV = "SCA_PLAN_SKILL_NAMES"
#: Skills with their own worker; every other skill branch goes to handoff, whatever the planner named.
SKILL_WORKERS = {"slack-read": "slack"}

#: Default for PLAN_GATE when the pipeline sets it; only its sign matters.
DEFAULT_RESPONSES = 3

#: A plan file older than this belongs to an earlier request whose reset was missed.
STALE_SEC = 3600.0

#: Never shown to the person; the final answer must not mention it.
INJECT_HEAD = "[작업 순서] 이 요청은 아래 갈래로 나눠 처리한다."

INJECT_TAIL_HEAD = "- 의존이 없는 갈래는 다음 응답에서 함께 부른다. 이미 끝낸 갈래는 다시 하지 않는다\n"
INJECT_TAIL_DELEGATION = (
    "- 위임이 적힌 갈래는 Agent(subagent_type=\"<위임>\")에 범위, 목표, 금지 조건, 반환 형식, 종료 기한 "
    "다섯 항목으로 맡긴다\n"
)
FORCE_PARALLEL_ENV = "SCA_PLAN_FORCE_PARALLEL"
#: One branch has nothing to run beside it.
FORCE_PARALLEL_MIN = 2
#: Written as the calls to make, not as advice.
FORCE_PARALLEL_HEAD = (
    "- 아래 Agent 호출을 지시문을 고치지 않고 지금 다음 응답 하나에 모두 함께 낸다. 지시문에 절차를 더하지 않는다. "
    "이 갈래들을 직접 조회로 대신하지 않는다. 결과가 모두 돌아온 뒤 합쳐서 답한다\n"
)
INJECT_RETRY_DELEGATION = (
    "- 답하기 전에 완료 조건을 하나씩 대조한다. 충족을 확인하지 못한 조건은 직접 조회하지 않고, 실패 사유와 "
    "바꿔 쓸 도구나 원천을 지시문에 적어 맞는 작업자에게 다시 맡긴다. 맞는 작업자가 없으면 handoff 에 다시 맡긴다. "
    "다시 맡기는 지시문의 금지 조건은 처음 지시문 것을 그대로 쓴다. 모든 경로가 막힌 조건만 시도한 경로와 오류를 적는다"
)
INJECT_TAIL_END = (
    "- 갈래가 요청과 맞지 않거나 빠진 일이 있으면 요청을 따른다\n"
    "- 이 안내는 내부 작업 순서다. 답변에 이 안내, 작업 순서, 계획, 훅을 언급하지 않는다"
)
INJECT_TAIL = INJECT_TAIL_HEAD + INJECT_TAIL_END

#: The pipeline sets it only with SCA_PLAN_INTAKE too.
INTAKE_INJECT_ENV = "SCA_PLAN_INTAKE_INJECT"
INJECT_HEAD_COMPACT = "[작업 기준] 이 요청은 아래 기준으로 답한다."
INJECT_ASSUMED = "- 가정을 답변에 밝혀 사용자가 고칠 수 있게 한다"
INJECT_CHECKS = (
    "- 답변은 이 기준으로 점검된다. 확인하지 못한 기준은 답하기 전에 다른 도구, 명령, 출처로 조회해 확정한다. "
    "모든 경로가 막힌 기준만 시도한 경로와 오류를 적는다"
)
#: guard/plan_start keeps its own copies (a test pins them equal).
INPUT_KINDS = ("given", "derived", "lookup", "guess", "ask")
OUTPUT_FORMS = ("한두줄", "문단", "목록", "표", "긴글")
INPUTS_MAX = 6
OUTPUT_ITEMS_MAX = 6
KIND_LOOKUP = "lookup"
KIND_GUESS = "guess"
KIND_ASK = "ask"
INJECT_LOOKUP = (
    "- lookup 입력은 도구로 찾아 채우고 '미확인' 으로 남기지 않는다. 제품·모델·서비스·회사·앱 이름의 정체이면 "
    "볼트 지식 색인과 메모리 색인을 먼저 보고, 없으면 웹검색으로 확인한다"
)
INJECT_GUESS = (
    "- guess 값은 사용자에게 안내됐을 수 있다. 도구 결과가 다르면 바꾸고 바꾼 점을 답에 한 문장으로 밝힌다. "
    "guess 가 제품·모델·서비스·회사·앱 이름의 정체이면 답하기 전에 볼트 지식 색인과 메모리 색인을 보고, 없으면 "
    "웹검색으로 확인한다"
)
#: What a planned answer keeps beside the expected items, and what it leaves out. The output judge
#: (finish_review) reads the same lines.
OUTPUT_KEEP = "항목 안의 세부와 출처, 막힌 항목의 시도한 경로·오류·풀리는 조건, 기한·경고"
OUTPUT_DROP = "요청 제약을 지켰다는 확인, 작업 과정 보고(지침이 요구한 항목은 제외), 묻지 않은 부가 집계와 교차 확인"
INJECT_OUTPUT = (
    "- 스킬·지침이 정한 답 형식·단계가 있으면 그것이 우선이고 기대 결과는 기본값이다. 정한 것이 없으면 기대 결과의 "
    f"형태와 항목대로 쓴다. {OUTPUT_KEEP}는 남기고, {OUTPUT_DROP}은 쓰지 않는다"
)
GUIDANCE_PRIORITY = "[지침 우선] {names} 의 답 형식·단계가 아래 기대 결과보다 우선한다"


GUIDE_RULE = (
    "[적용 지침] 이 있으면 그 지침이 요구한 항목·형식·단계는 [기대 결과] 와 달라도 위반이 아니다. "
    "missing_items 는 [적용 지침] 의 항목도 기준으로 삼고, 지침이 요구한 내용은 extra 에 넣지 않는다.\n"
)


def turn_guidance(env: Any = None) -> list[dict[str, str]]:
    """The {name, form} entries of GUIDANCE_ENV; [] when unset or malformed."""
    raw = (env if env is not None else os.environ).get(GUIDANCE_ENV, "")
    try:
        value = json.loads(str(raw).strip() or "[]")
    except ValueError:
        return []
    return [
        {"name": str(i["name"]).strip(), "form": str(i.get("form") or "").strip()}
        for i in (value if isinstance(value, list) else [])
        if isinstance(i, dict) and str(i.get("name") or "").strip()
    ]


def guide_section(spec: Mapping[str, Any]) -> str:
    """The output judge block naming the applied guidance; "" when the spec carries none."""
    entries = [e for e in spec.get("guidance_detail") or [] if isinstance(e, Mapping)]
    lines = "\n".join(f"- {e.get('name')}: {e.get('form') or ''}".rstrip(": ") for e in entries)
    return f"[적용 지침]\n{lines}\n\n" if entries else ""


def guidance_line() -> str:
    """The priority line placed before the expected output; "" when no guidance applies."""
    names = [e["name"] for e in turn_guidance()]
    return GUIDANCE_PRIORITY.format(names=", ".join(names)) if names else ""
#: Written to the once-only flag file when the intake text is on.
KIND_FULL = "full"
KIND_COMPACT = "compact"

_TYPE_LABEL = {"branch": "branch", "explore": "explore"}

#: guard/plan_steps.py, loaded by path: both files run as scripts.
PLAN_STEPS_SCRIPT = HOOK_SCRIPT.parent.parent / "plan_steps.py"
STEPS_HEAD = "[단계 실행] 이 요청은 아래 단계로 나눠 차례로 실행한다."
STEPS_WAITING_HEAD = "[승인 대기 단계] 이 스레드에 소유자 승인을 기다리는 단계가 있다."
STEPS_EXECUTOR = (
    "- 단계 실행은 Agent(subagent_type=\"executor\")에 맡긴다. "
    "[승인 필요] 단계 앞까지(없으면 끝까지)의 단계를 Agent 호출 한 번에 모두 넘긴다. 단계마다 따로 부르지 않는다. "
    "지시문에 단계 목록, 장부 명령, 단계별 스킬 이름을 그대로 넣는다. "
    "메인은 장부 명령을 직접 부르지 않고 실행 결과를 받아 답만 쓴다\n"
)
STEPS_EXECUTOR_APPROVE = (
    "- 이번 말이 소유자의 승인이면 Agent(subagent_type=\"executor\") 하나에 승인 기록과 남은 단계를 함께 넘긴다. "
    "지시문 첫 줄에 `{cmd} approve` 를 부르고 '승인 기록' 출력을 확인한 뒤 남은 단계를 실행하라고 적는다. "
    "남은 단계 목록, 장부 명령, 승인된 단계에 --approved 를 쓴다는 것도 적는다\n"
    "- 취소면 executor 에게 `{cmd} cancel` 만 부르게 한다. 다른 요청이면 장부를 그대로 두고 그 요청을 처리한다\n"
)


def _steps_self_approve(cmd: str) -> str:
    return (
        f"- 이번 말이 소유자의 승인이면 다른 일보다 먼저 `{cmd} approve` 를 부르고, "
        "'승인 기록' 출력을 확인한 뒤 남은 단계를 이어서 실행한다\n"
        f"- 취소면 `{cmd} cancel` 을 부른다. 다른 요청이면 장부를 그대로 두고 그 요청을 처리한다\n"
    )


def _steps_module() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("_plan_steps_gate", PLAN_STEPS_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def steps_text(transcript: str, plan: dict[str, Any] | None, delegation: bool = False) -> str:
    """The step block to inject: this request's new ledger, or a ledger from an
    earlier turn that waits for approval. "" when there is neither."""
    try:
        module = _steps_module()
        path = module.ledger_path(transcript)
        ledger = module.read(path)
    except Exception:  # noqa: BLE001 - no step text is the safe answer
        return ""
    if ledger is None or ledger.get("status") != "active":
        return ""
    cmd = module.command_prefix(path)
    created = str((plan or {}).get("steps_ledger") or "").startswith("created")
    waiting = module.waiting_approval(ledger)
    if waiting and not created and ledger.get("turn") != os.environ.get("TURN_ID"):
        return (
            f"{STEPS_WAITING_HEAD}\n{module.render(ledger)}\n"
            + (STEPS_EXECUTOR_APPROVE.format(cmd=cmd) if delegation else _steps_self_approve(cmd))
            + "- 이 안내는 내부 작업 순서다. 답변에 이 안내, 장부, 훅을 언급하지 않는다"
        )
    if not created:
        return ""
    return (
        f"{STEPS_HEAD}\n{module.render(ledger)}\n"
        f"- 장부 명령 : `{cmd}` 뒤에 start N, done N 메모, fail N 사유, show 중 하나를 붙여 Bash 로 부른다\n"
        "- 단계마다 start 로 시작하고 끝나면 done 을 부른다. 한 단계에 행동 하나만 한다. "
        "스킬이 적힌 단계는 Skill 도구로 그 스킬을 먼저 연다. Skill 도구가 없으면 SKILL.md 를 읽는다\n"
        "- 실패하면 fail 을 부르고 출력된 새 단계를 따른다. "
        "상한에 닿았다는 출력이면 멈추고 실패 단계와 사유를 보고한다\n"
        + (STEPS_EXECUTOR if delegation else "")
        + "- [승인 필요] 단계에 닿으면 그 앞에서 멈춘다. "
        "한 단계와 승인할 내용을 적어 답하고 답 끝에 [[ASK]] 를 붙인다\n"
        "- 이 안내는 내부 작업 순서다. 답변에 이 안내, 장부, 훅을 언급하지 않는다"
    )


def plan_path(transcript_path: str) -> Path:
    return Path(transcript_path + ".plan.json")


def injected_path(transcript_path: str) -> Path:
    return Path(transcript_path + ".plan.injected")


def threshold_from_env(env: dict[str, str] | os._Environ[str] | None = None) -> int:
    """PLAN_GATE as an int; 0 (off) when absent, empty or not a number."""
    raw = (env if env is not None else os.environ).get(PLAN_GATE_ENV, "")
    try:
        return int(str(raw).strip() or 0)
    except ValueError:
        return 0


def delegation_from_env(env: dict[str, str] | os._Environ[str] | None = None) -> bool:
    """AGENT_DELEGATION on: set and not "0". Absent or empty means off."""
    raw = (env if env is not None else os.environ).get(AGENT_DELEGATION_ENV, "")
    return str(raw).strip() not in ("", "0")


def force_parallel_from_env(env: dict[str, str] | os._Environ[str] | None = None) -> bool:
    """SCA_PLAN_FORCE_PARALLEL on: set and not "0"."""
    raw = (env if env is not None else os.environ).get(FORCE_PARALLEL_ENV, "")
    return str(raw).strip() not in ("", "0")


def intake_inject_from_env(env: dict[str, str] | os._Environ[str] | None = None) -> bool:
    """SCA_PLAN_INTAKE_INJECT on: set and not "0"."""
    raw = (env if env is not None else os.environ).get(INTAKE_INJECT_ENV, "")
    return str(raw).strip() not in ("", "0")


class IntakeView(NamedTuple):
    """One shape for v1 (assumed/missing/expected_output/checks) and v2
    (inputs/output) intake fields. ``assumed``, ``missing`` and ``checks`` keep
    the raw v1 values; for v2 the first two are derived from guess and ask
    inputs and ``checks`` is None."""

    schema: int
    expected: Any
    assumed: list[Any]
    missing: list[Any]
    checks: list[Any] | None
    inputs: list[dict[str, str]]
    output_form: str
    output_items: list[str]


def _clean_inputs(raw: Any) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        name, value, kind, reason = (item.get(key) for key in ("name", "value", "kind", "reason"))
        if not (isinstance(name, str) and name.strip() and isinstance(value, str) and kind in INPUT_KINDS):
            continue
        found.append({
            "name": name.strip(), "value": value.strip(), "kind": kind,
            "reason": reason.strip() if isinstance(reason, str) else "",
        })
    return found[:INPUTS_MAX]


def _clean_output(raw: Any) -> tuple[str, list[str]]:
    if not isinstance(raw, dict) or raw.get("form") not in OUTPUT_FORMS:
        return "", []
    items = raw.get("items")
    texts = [i.strip() for i in items if isinstance(i, str) and i.strip()] if isinstance(items, list) else []
    return raw["form"], texts[:OUTPUT_ITEMS_MAX]


def intake_view(plan: dict[str, Any]) -> IntakeView:
    if isinstance(plan.get("inputs"), list) or isinstance(plan.get("output"), dict):
        inputs = _clean_inputs(plan.get("inputs"))
        form, items = _clean_output(plan.get("output"))
        guessed = [f"{i['name']}: {i['value']}" for i in inputs if i["kind"] == KIND_GUESS]
        asked = [i["name"] for i in inputs if i["kind"] == KIND_ASK]
        return IntakeView(2, "", guessed, asked, None, inputs, form, items)
    assumed, missing, checks = plan.get("assumed"), plan.get("missing"), plan.get("checks")
    return IntakeView(
        1, plan.get("expected_output"),
        assumed if isinstance(assumed, list) else [], missing if isinstance(missing, list) else [],
        checks if isinstance(checks, list) else None, [], "", [],
    )


def _intake_parts(plan: dict[str, Any]) -> tuple[str, list[str], list[tuple[str, str]]]:
    """expected_output, assumed and checks; a malformed field or entry is dropped."""
    view = intake_view(plan)
    expected = view.expected.strip() if isinstance(view.expected, str) else ""
    assumed = [a.strip() for a in view.assumed if isinstance(a, str) and a.strip()]
    checks = []
    for item in view.checks or []:
        if not (isinstance(item, dict) and isinstance(item.get("what"), str) and isinstance(item.get("how"), str)):
            continue
        if item["what"].strip():
            checks.append((item["what"].strip(), item["how"].strip()))
    return expected, assumed, checks


def _intake_lines_v2(view: IntakeView) -> list[str]:
    lines = []
    if view.inputs:
        lines.append("입력 :")
        lines += [f"- {i['name']}: {i['value'] or '미정'} ({i['kind']})" for i in view.inputs]
    if view.output_form:
        shape = " / ".join([view.output_form, ", ".join(view.output_items)]) if view.output_items else view.output_form
        if priority := guidance_line():
            lines.append(priority)
        lines.append(f"기대 결과 : {shape}")
    kinds = {i["kind"] for i in view.inputs}
    if KIND_LOOKUP in kinds:
        lines.append(INJECT_LOOKUP)
    if KIND_GUESS in kinds:
        lines.append(INJECT_GUESS)
    if view.output_form:
        lines.append(INJECT_OUTPUT)
    return lines


def _intake_lines(plan: dict[str, Any]) -> list[str]:
    view = intake_view(plan)
    if view.schema == 2:
        return _intake_lines_v2(view)
    expected, assumed, checks = _intake_parts(plan)
    lines = []
    if expected:
        if priority := guidance_line():
            lines.append(priority)
        lines.append(f"기대 결과 : {expected}")
    if assumed:
        lines += [f"가정 : {' / '.join(assumed)}", INJECT_ASSUMED]
    if checks:
        lines.append("확인 기준 :")
        lines += [f"{i}. {what} (확인 : {how})" for i, (what, how) in enumerate(checks, start=1)]
        lines.append(INJECT_CHECKS)
    return lines


def has_compact_intake(plan: dict[str, Any]) -> bool:
    view = intake_view(plan)
    if view.schema == 2:
        return bool(view.inputs or view.output_form)
    expected, _, checks = _intake_parts(plan)
    return bool(expected or checks)


def render_compact(plan: dict[str, Any]) -> str:
    return "\n".join([INJECT_HEAD_COMPACT, *_intake_lines(plan), INJECT_TAIL_END])


def skill_names(env: dict[str, str] | os._Environ[str] | None = None) -> frozenset[str]:
    env = env if env is not None else os.environ
    names: set[str] = set()
    for key in (SKILL_NAMES_ENV, SKILLS_ENV):
        try:
            value = json.loads(env.get(key, "") or "[]")
        except ValueError:
            continue
        for item in value if isinstance(value, list) else []:
            name = item.get("name") if isinstance(item, dict) else item
            if isinstance(name, str) and name.strip():
                names.add(name.strip())
    return frozenset(names)


def _branch_skill(branch: dict[str, Any], skills: frozenset[str]) -> str:
    source = str(branch.get("source") or "").strip()
    bare = source.rsplit(":", 1)[-1]
    return bare if bare in skills else ""


def branch_delegate(branch: dict[str, Any], skills: frozenset[str]) -> str:
    """The worker that runs the branch on a delegating turn. The main calls no tool, so a branch
    without one goes to handoff, which is also the one worker a single-change turn may use.
    The planner misnames skill branches (lookup, slack), so those are fixed here."""
    delegate = str(branch.get("delegate") or "none")
    skill = _branch_skill(branch, skills)
    if skill:
        return SKILL_WORKERS.get(skill, HANDOFF_NAME)
    if delegate == "none":
        return HANDOFF_NAME
    return delegate


def _quoted_target(source: str) -> str:
    """The branch source as a quoted object, so a prose source still names a target for brief_guard."""
    text = source.strip()
    if len(text) < 2 or "`" in text:
        return source
    return f"`{text}`"


def delegation_brief(branch: dict[str, Any], skills: frozenset[str] = frozenset(), delegate: str = "") -> str:
    """A finished brief the main sends unchanged. An investigating worker also gets the stop
    condition and the target rule brief_guard asks for."""
    skill = _branch_skill(branch, skills)
    step = f" / 절차: Skill 도구로 {skill} 스킬을 먼저 연다" if skill else ""
    source = str(branch.get("source", ""))
    if delegate in INVESTIGATING_WORKERS:
        step += f" / {INVESTIGATION_LIMIT}"
        source = _quoted_target(source)
    return (
        f"범위: {source} / 목표: {branch.get('goal', '')} / "
        f"금지: 외부 쓰기 금지 / 반환: {branch.get('returns', '')} (항목당 한 줄){step}"
    )


def branch_deps(branch: dict[str, Any], index: int, count: int) -> list[int]:
    """Real prerequisites of branch ``index`` (1-based). Dangling, self, non-integer and
    non-list refs are dropped: the planner emits them, and one would make an independent branch wait forever."""
    raw = branch.get("depends_on")
    if not isinstance(raw, list):
        return []
    deps = {d for d in raw if isinstance(d, int) and not isinstance(d, bool) and 1 <= d <= count and d != index}
    return sorted(deps)


def _parallel_calls(plan: dict[str, Any], skills: frozenset[str] | None = None) -> list[str]:
    """Agent calls for the branches that depend on nothing."""
    skills = skill_names() if skills is None else skills
    calls = []
    branches = plan.get("branches") or []
    for i, branch in enumerate(branches, start=1):
        if not isinstance(branch, dict) or branch_deps(branch, i, len(branches)):
            continue
        worker = branch_delegate(branch, skills)
        brief = delegation_brief(branch, skills, worker)
        calls.append(f'  Agent(subagent_type="{worker}", prompt="{brief}")')
    return calls


def render(
    plan: dict[str, Any], delegation: bool = False, force_parallel: bool = False, intake: bool = False,
) -> str:
    skills = skill_names()
    direct = lite_change.is_change_plan(plan)
    lines = [INJECT_HEAD, f"유형 : {_TYPE_LABEL.get(str(plan.get('type')), plan.get('type'))}"]
    done_when = [str(c) for c in plan.get("done_when") or [] if str(c).strip()]
    if done_when:
        lines.append("완료 조건 : " + " / ".join(done_when))
    all_branches = plan.get("branches") or []
    for i, branch in enumerate(all_branches, start=1):
        if not isinstance(branch, dict):
            continue
        depends = ", ".join(str(d) for d in branch_deps(branch, i, len(all_branches))) or "없음"
        line = (
            f"{i}. 목표 : {branch.get('goal', '')} / 원천 : {branch.get('source', '')} / "
            f"의존 : {depends} / 반환 : {branch.get('returns', '')}"
        )
        if delegation:
            line += f" / 위임 : {branch_delegate(branch, skills)}"
        lines.append(line)
    if done_when and delegation:
        lines.append(INJECT_RETRY_DELEGATION)
    elif done_when:
        lines.append(
            "- 답하기 전에 완료 조건을 하나씩 대조한다. 충족을 확인하지 못한 조건은 답하기 전에 다른 도구, 명령, "
            "출처로 조회해 확정한다. 모든 경로가 막힌 조건만 시도한 경로와 오류를 적는다"
        )
    if plan.get("type") == "explore":
        lines.append("- explore 유형이다. 첫 갈래 결과를 보고 다음 조회를 정한다")
    if intake:
        lines += _intake_lines(plan)
    if (guide := lite_change.guide_text(plan)) and not lite_change.guide_delivered(plan):
        lines.append(guide)
    tail = INJECT_TAIL_HEAD + (INJECT_TAIL_DELEGATION if delegation and not direct else "")
    calls = _parallel_calls(plan, skills) if delegation and force_parallel and not direct else []
    if len(calls) >= FORCE_PARALLEL_MIN:
        tail += FORCE_PARALLEL_HEAD + "\n".join(calls) + "\n"
    return "\n".join(lines) + "\n" + tail + INJECT_TAIL_END


def _read_plan(path: Path, now: float) -> dict[str, Any] | None:
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(plan, dict):
        return None
    stamp = plan.get("finished_at") or plan.get("started_at") or 0
    if not isinstance(stamp, (int, float)) or now - stamp > STALE_SEC:
        return None
    return plan


def decide(data: dict[str, Any], now: float | None = None) -> tuple[str, str]:
    """(verdict, context). Only verdict ``inject`` carries context."""
    if threshold_from_env() <= 0:
        return "off", ""
    if data.get("agent_id"):
        # Claude Code hands a worker's hook the main session's transcript_path
        # plus agent_id.
        return "subagent", ""
    transcript = data.get("transcript_path")
    if not transcript:
        return "no_transcript", ""
    path = plan_path(transcript)
    plan = _read_plan(path, time.time() if now is None else now)
    if plan is None:
        return "no_plan", ""
    delegation = delegation_from_env()
    status = plan.get("status")
    if status == "pending":
        return "pending", ""
    steps = steps_text(transcript, plan if status == "ok" else None, delegation)
    if status != "ok":
        if steps and _claim_flag(transcript, ""):
            return "inject", steps
        return "plan_failed", ""
    intake = intake_inject_from_env()
    compact = (plan.get("type") == "short" or not plan.get("branches")) and not lite_change.is_change_plan(plan)
    show_compact = intake and has_compact_intake(plan)
    if compact and not show_compact:
        if steps and _claim_flag(transcript, ""):
            return "inject", steps
        return "short", ""
    try:
        # O_EXCL: parallel calls of one response run this hook at once.
        fd = os.open(injected_path(transcript), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return "already", ""
    except OSError:
        return "flag_error", ""
    try:
        if intake:
            os.write(fd, (KIND_COMPACT if compact else KIND_FULL).encode())
    except OSError:
        pass
    finally:
        os.close(fd)
    force = force_parallel_from_env() or delegation
    body = render_compact(plan) if compact else render(plan, delegation, force, intake)
    return "inject", "\n\n".join(part for part in (body, steps) if part)


def _claim_flag(transcript: str, kind: str) -> bool:
    """Create the once-per-request flag; False when it exists or fails."""
    try:
        fd = os.open(injected_path(transcript), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return False
    try:
        if kind:
            os.write(fd, kind.encode())
    except OSError:
        pass
    finally:
        os.close(fd)
    return True


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    verdict, context = decide(call.data)
    return hookkit.GuardResult(context=context) if verdict == "inject" else None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))


def output_reminder(spec: dict[str, Any]) -> str:
    """The expected output, restated on a planned turn's block: the rewrite reads the block reason, not the
    plan injected many tool results earlier."""
    shape = " / ".join([str(spec["form"]), ", ".join(spec.get("items") or [])]) if spec.get("items") else spec["form"]
    names = [str(n) for n in spec.get("guidance") or [] if str(n).strip()]
    if names:
        priority = GUIDANCE_PRIORITY.format(names=", ".join(names)).replace("아래 ", "")
        return (
            f"다시 쓸 때도 {priority}. 지침이 정한 것이 없는 부분만 기대 결과({shape})를 따른다. "
            f"{OUTPUT_KEEP}는 남기고, {OUTPUT_DROP}은 쓰지 않는다."
        )
    return f"다시 쓸 때도 기대 결과({shape})대로 쓴다. {OUTPUT_KEEP}는 남기고, {OUTPUT_DROP}은 쓰지 않는다."
