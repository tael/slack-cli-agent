"""Planner subagent helpers: reply parser and system prompt builder.

Standard library only; plan_start is loaded by path when this file runs as a
script without the package.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

PLAN_START_SCRIPT = Path(__file__).resolve().parent / "plan_start.py"

OUTPUT_FORMAT_LINE = (
    "[출력] 첫 줄부터 JSON 객체 하나만 출력한다. 설명·코드펜스 없음. 키는 type, branches, done_when, "
    "inputs, ask, output, work 다. branches 원소는 goal, source, depends_on, delegate, returns 다. "
    "inputs 는 최대 6개다\n"
)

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
    steps: str = "",
) -> str:
    ps = _plan_start()
    text = ps.planner_prompt(
        delegation, workflows, intake, sources, refine, intake_version, steps,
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
    return text.rstrip("\n") + "\n" + OUTPUT_FORMAT_LINE
