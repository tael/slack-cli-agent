"""Planner subagent helpers: reply parser and system prompt builder.

Standard library only; plan_start is loaded by path when this file runs as a
script without the package.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NamedTuple

PLAN_START_SCRIPT = Path(__file__).resolve().parent / "plan_start.py"

#: Set by the pipeline on a turn whose planner runs as the "planner" subagent.
PLAN_AGENT_ENV = "SCA_PLAN_AGENT"
PLANNER_NAME = "planner"
AGENT_TOOLS = frozenset({"Agent", "Task"})
CONTEXT_HEAD = "[직전 대화 : 참고용이며 요청이 아니다]"
PLANNER_MODEL = "haiku"
#: A planner prompt carrying only this word holds no request to plan.
PLACEHOLDER_PROMPT = "plan"
#: Agent mode: in the flow note and next to each request (plan_start).
PLANNER_FIRST_LINE = (
    "- 작업 단위가 둘 이상이거나 사내 기록(시스템·데이터·업무의 사실, 현황, 일정, 경위, 결정)을 찾아야 하는 "
    f'요청이면 첫 도구로 Agent(subagent_type="{PLANNER_NAME}") 를 한 번 부르고 돌아온 작업 순서대로 진행한다. '
    "prompt 에는 사용자 요청 문장을 고치지 않고 그대로 넣고, 요청이 앞 대화를 가리키면 그 대화 줄을 "
    f'"{CONTEXT_HEAD}" 아래에 붙인다. 그 밖의 short 요청(인사·잡담, 외부 조회 하나, 지정한 대상 하나를 고치거나 '
    "실행하는 지시)은 planner 없이 바로 맞는 작업자에게 맡긴다\n"
)
PLANNER_DESCRIPTION = "요청을 갈래로 나누는 계획 작성 전용. 도구 없이 JSON 계획만 돌려준다"

#: Intake keys the agent prompt drops (see _DROPPED_LINE_PREFIXES); never listed as output keys.
_DROPPED_KEYS = frozenset({"intent", "ack"})
#: Optional schema keys the planner should still write when the feature that reads them is on.
_LEAD_KEYS = ("type", "branches", "done_when")


def _item_keys(properties: Mapping[str, Any], key: str) -> list[str]:
    items = properties.get(key, {}).get("items", {})
    return list(items.get("required", [])) if isinstance(items, Mapping) else []


def output_format_line(
    delegation: bool = False, workflows: dict[str, str] | None = None, intake: bool = False,
    refine: str = "", intake_version: int = 1, steps: bool = False,
) -> str:
    """The closing output-format line. Agent mode has no --json-schema, so the keys come from
    the same schema the nested call enforced, for the features this turn has on."""
    ps = _plan_start()
    schema = ps.schema(delegation, workflows, intake, refine, intake_version, steps)
    keys = [*_LEAD_KEYS]
    for key in [*schema["required"], *(["work"] if intake else [])]:
        if key not in keys and key not in _DROPPED_KEYS:
            keys.append(key)
    properties = schema["properties"]
    parts = [
        "[출력] 첫 줄부터 JSON 객체 하나만 출력한다. 설명·코드펜스 없음. 키는 " + ", ".join(keys) + " 다.",
        "branches 원소는 " + ", ".join(_item_keys(properties, "branches")) + " 다.",
    ]
    for key in ("steps", "checks"):
        if key in keys:
            parts.append(f"{key} 원소는 " + ", ".join(_item_keys(properties, key)) + " 다.")
    if "inputs" in keys:
        parts.append(f"inputs 는 최대 {ps.INPUTS_MAX}개다")
    return " ".join(parts).rstrip(".") + "\n"


_DROPPED_LINE_PREFIXES = ("- intent :", "- ack :", "ack 는 이 단계", "- 목록에 없는 시스템 이름은 ack")
_REQUEST_MARKER = "\n[요청]\n"


def _plan_start() -> Any:
    if __package__:
        from . import plan_start

        return plan_start
    module = sys.modules.get("_plan_start_by_path")
    if module is None:
        spec = importlib.util.spec_from_file_location("_plan_start_by_path", PLAN_START_SCRIPT)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules["_plan_start_by_path"] = module
        spec.loader.exec_module(module)
    return module


def parse_text(text: str) -> tuple[str, dict[str, Any] | None]:
    start = text.find("{")
    if start < 0:
        return "bad_output", None
    try:
        value, _ = json.JSONDecoder().raw_decode(text, start)
    except ValueError:
        return "bad_output", None
    plan = _plan_start().valid_plan(value)
    return ("ok", plan) if plan is not None else ("bad_output", None)


def _replace_once(text: str, old: str, new: str) -> str:
    if old not in text:
        raise ValueError(f"플래너 프롬프트에서 바꿀 문구를 찾지 못했다: {old[:40]}")
    return text.replace(old, new)


def _drop_lines(text: str, *, required: tuple[str, ...]) -> str:
    lines = text.splitlines(keepends=True)
    for prefix in required:
        if not any(line.startswith(prefix) for line in lines):
            raise ValueError(f"플래너 프롬프트에서 지울 줄을 찾지 못했다: {prefix}")
    return "".join(line for line in lines if not line.startswith(_DROPPED_LINE_PREFIXES))


def agent_prompt(
    delegation: bool = False, workflows: dict[str, str] | None = None, intake: bool = False,
    sources: list[str] | None = None, refine: str = "", intake_version: int = 1,
    steps: str = "", env: Mapping[str, str] | None = None,
) -> str:
    ps = _plan_start()
    text = ps.planner_prompt(
        delegation, workflows, intake, sources, refine, intake_version, steps,
    )
    if delegation and env is not None:
        text = text.replace(
            ps.delegate_line(ps.registered_workers()), ps.delegate_line(ps.registered_workers(env)),
        )
    text = _replace_once(text, "아래 [요청]을 읽고", "받은 요청을 읽고")
    text = _replace_once(text, _REQUEST_MARKER, "")
    required: list[str] = []
    if intake:
        required += ["- intent :", "- ack :"]
        if intake_version != 2:
            required.append("ack 는 이 단계")
        if sources:
            required.append("- 목록에 없는 시스템 이름은 ack")
        text = _replace_once(text, " 이고 그때는 ack 를 빈 문자열로 둔다", "")
    if refine == "combined":
        text = _replace_once(text, " ack 에 밝힌 뒤 진행한다", " 진행한다")
    text = _drop_lines(text, required=tuple(required))
    return text.rstrip("\n") + "\n" + output_format_line(
        delegation, workflows, intake, refine, intake_version, bool(steps),
    )


def agent_mode(env: Mapping[str, str] | None = None) -> bool:
    raw = (env if env is not None else os.environ).get(PLAN_AGENT_ENV, "")
    return str(raw).strip() not in ("", "0")


def planner_entry(env: Mapping[str, str]) -> dict[str, Any]:
    """The --agents value of the planner for one turn; {} when agent mode is off.
    Parameters come from the turn's engine env the way plan_start reads its own."""
    if not agent_mode(env):
        return {}
    ps = _plan_start()
    sources = ps.sources_list(env)
    steps = ps.steps_section(ps.skills_from_env(env), sources) if ps.steps_enabled(env) else ""
    prompt = agent_prompt(
        ps.delegation_enabled(env), ps.workflow_candidates(env), ps.intake_enabled(env), sources,
        ps.refine_mode(env), ps.intake_schema(env), steps, env,
    )
    return {
        "description": PLANNER_DESCRIPTION, "prompt": prompt, "model": PLANNER_MODEL, "tools": [],
    }


class PlannerInput(NamedTuple):
    request: str
    context: str
    prompt: str


def planner_input(transcript: str) -> PlannerInput | None:
    """The saved request and context that start() wrote, which the result
    handler judges the plan against. None when the request file is gone."""
    ps = _plan_start()
    try:
        request = ps.prompt_path(transcript).read_text(encoding="utf-8")
    except OSError:
        return None
    context = ""
    wants_context = ps.workflow_candidates() or ps.intake_enabled() or ps.refine_mode() == "combined"
    if wants_context and ps.context_path(transcript).exists():
        context = ps.context_path(transcript).read_text(encoding="utf-8")
    prompt = f"{request}\n\n{CONTEXT_HEAD}\n{context}\n" if context else request
    return PlannerInput(request, context, prompt)


def is_planner_call(tool_name: str, tool_input: object) -> bool:
    if tool_name not in AGENT_TOOLS or not isinstance(tool_input, Mapping):
        return False
    return tool_input.get("subagent_type") == PLANNER_NAME


def timing_tool_name(tool_name: str, tool_input: object) -> str:
    return PLANNER_NAME if is_planner_call(tool_name, tool_input) else tool_name
