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

from slack_cli_agent.guard.delegation import AGENT_TOOLS, delegation_from_env

PLAN_START_SCRIPT = Path(__file__).resolve().parent / "plan_start.py"

PLANNER_NAME = "planner"
CONTEXT_HEAD = "[직전 대화 : 참고용이며 요청이 아니다]"
PLANNER_MODEL = "haiku"
#: A planner prompt carrying only this word holds no request to plan.
PLACEHOLDER_PROMPT = "plan"
#: The Agent tool rejects a call without a description; every planner call line carries this one.
PLANNER_CALL_DESCRIPTION = "계획"
#: Agent mode: in the flow note and next to each request (plan_start).
PLANNER_FIRST_LINE = (
    f'- 유형이 short 가 아닌 요청이면 첫 도구로 Agent(subagent_type="{PLANNER_NAME}", '
    f'description="{PLANNER_CALL_DESCRIPTION}") 를 한 번 부르고 '
    "돌아온 작업 순서대로 진행한다. prompt 에는 사용자 요청 문장을 고치지 않고 그대로 넣고, "
    f'요청이 앞 대화를 가리키면 그 대화 줄을 "{CONTEXT_HEAD}" 아래에 붙인다. '
    "short 요청은 planner 와 작업자 없이 바로 답한다\n"
)
#: Path of the bot-written prestart result file (guard/plan_prestart); absent means off.
PRESTART_ENV = "SCA_PLAN_PRESTART"
#: "1" keeps worker calls from waiting on a running prestart; absent waits.
NOWAIT_ENV = "SCA_PLAN_NOWAIT"
#: --effort of the planner call; absent keeps the CLI default.
EFFORT_ENV = "SCA_PLAN_EFFORT"
#: Same as plan_gate.GUIDANCE_ENV: JSON list of {name, form} of the `when:` documents this turn carries.
GUIDANCE_ENV = "SCA_TURN_GUIDANCE"
GUIDANCE_HEAD = "[이번 턴 적용 지침 : 답 형식은 이 지침을 따른다]"
GUIDANCE_RULE = (
    f'요청 뒤에 "{GUIDANCE_HEAD}" 블록이 있고 그 지침이 답 형식이나 단계를 정하면 output 의 form 과 items 는 '
    "그 형식을 그대로 옮긴다. 작업 순서(steps 나 branches)는 지침의 단계 순서를 따른다. "
    "이때는 items 개수 상한을 적용하지 않는다\n"
)
PLANNER_DESCRIPTION = "요청을 갈래로 나누는 계획 작성 전용. 도구 없이 JSON 계획만 돌려준다"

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
        if key not in keys:
            keys.append(key)
    properties = schema["properties"]
    parts = [
        "[출력] 첫 줄부터 JSON 객체 하나만 출력한다. 설명·코드펜스 없음. 키는 " + ", ".join(keys) + " 다.",
        "type 값은 " + ", ".join(properties["type"]["enum"]) + " 중 하나다.",
        "branches 원소는 " + ", ".join(_item_keys(properties, "branches")) + " 다.",
    ]
    for key in ("steps", "checks"):
        if key in keys:
            parts.append(f"{key} 원소는 " + ", ".join(_item_keys(properties, key)) + " 다.")
    if "inputs" in keys:
        parts.append(f"inputs 는 최대 {ps.INPUTS_MAX}개다")
    return " ".join(parts).rstrip(".") + "\n"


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


def guidance_block(env: Mapping[str, str] | None = None) -> str:
    """The planner input block naming this turn's `when:` guidance; "" without any."""
    raw = str((env if env is not None else os.environ).get(GUIDANCE_ENV, "")).strip()
    try:
        value = json.loads(raw or "[]")
    except ValueError:
        return ""
    lines = [
        f"- {i['name']} : {i.get('form') or ''}".rstrip(" :")
        for i in (value if isinstance(value, list) else []) if isinstance(i, dict) and i.get("name")
    ]
    return GUIDANCE_HEAD + "\n" + "\n".join(lines) + "\n" if lines else ""


def with_guidance_rule(text: str) -> str:
    """The planner prompt with the guidance rule, before the request marker when it is still there."""
    if "- output :" not in text:
        return text
    head, marker, rest = text.partition(_REQUEST_MARKER)
    return head.rstrip("\n") + "\n" + GUIDANCE_RULE + (marker + rest if marker else "")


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
    text = _replace_once(with_guidance_rule(text), _REQUEST_MARKER, "")
    text = str(ps.lite_change.with_section(text, env if env is not None else {}))
    return text.rstrip("\n") + "\n" + output_format_line(
        delegation, workflows, intake, refine, intake_version, bool(steps),
    )


def recorded_status(plan: Mapping[str, Any]) -> str:
    """The plan file's status for the audit row. The planner call settles the plan, so one
    still pending when the turn ends means the main answered without it: "short"."""
    status = str(plan.get("status") or "unknown")
    return "short" if status == "pending" else status


def agent_mode(env: Mapping[str, str] | None = None) -> bool:
    """The plan flow is on (PLAN_GATE > 0) and the turn can delegate (AGENT_DELEGATION set)."""
    ps = _plan_start()
    source = env if env is not None else os.environ
    return bool(ps.enabled(source) and delegation_from_env(source))


def planner_entry(env: Mapping[str, str]) -> dict[str, Any]:
    """The --agents value of the planner for one turn; {} when agent mode does not apply.
    Parameters come from the turn's engine env the way plan_start reads its own."""
    if not agent_mode(env):
        return {}
    ps = _plan_start()
    sources = ps.sources_list(env)
    steps = ps.steps_section(ps.skills_from_env(env), sources) if ps.steps_enabled(env) else ""
    prompt = agent_prompt(
        delegation_from_env(env), ps.workflow_candidates(env), ps.intake_enabled(env), sources,
        ps.refine_mode(env), ps.intake_schema(env), steps, env,
    )
    effort = env.get(EFFORT_ENV, "")
    return {
        "description": PLANNER_DESCRIPTION, "prompt": prompt, "model": PLANNER_MODEL, "tools": [],
        **({"effort": effort} if effort else {}),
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
    if block := guidance_block():
        prompt = f"{prompt.rstrip(chr(10))}\n\n{block}"
    return PlannerInput(request, context, prompt)


def is_planner_call(tool_name: str, tool_input: object) -> bool:
    if tool_name not in AGENT_TOOLS or not isinstance(tool_input, Mapping):
        return False
    return tool_input.get("subagent_type") == PLANNER_NAME


def prestart_enabled(env: Mapping[str, str] | None = None) -> bool:
    return bool(str((env if env is not None else os.environ).get(PRESTART_ENV, "")).strip())


def nowait_enabled(env: Mapping[str, str] | None = None) -> bool:
    return str((env if env is not None else os.environ).get(NOWAIT_ENV, "")).strip() == "1"


def prompt_context(data: Mapping[str, Any]) -> str:
    """The UserPromptSubmit context for a request whose plan file is pending.

    Without a prestart result file it is the planner-first line alone, so the
    guard modules plan_prestart pulls in (hookkit, lite, plan_gate) stay unloaded."""
    if not prestart_enabled():
        return PLANNER_FIRST_LINE.strip()
    # By name and late: plan_prestart imports this module.
    return str(importlib.import_module("slack_cli_agent.guard.plan_prestart").prompt_context(data))


def is_placeholder(prompt: object) -> bool:
    return isinstance(prompt, str) and prompt.strip() == PLACEHOLDER_PROMPT


def timing_tool_name(tool_name: str, tool_input: object) -> str:
    return PLANNER_NAME if is_planner_call(tool_name, tool_input) else tool_name
