"""PreToolUse guard: on a delegating turn the main calls only workers.

When the engine set AGENT_DELEGATION, every tool call the main makes other
than Agent or Task is denied, whatever PLAN_GATE says, except a Read of an
image attached to the current request. A worker's own calls
(hook input carries agent_id) and the nested planner and verifier sessions
are skipped. The main cannot simply be given ``--tools Agent``: Claude Code
then refuses to start workers with zero tools.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit, lite, lite_change
    from slack_cli_agent.guard.pretool import agent_cap, lite_counter, plan_gate
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, lite, lite_change
    from slack_cli_agent.guard.pretool import agent_cap, lite_counter, plan_gate

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "main_direct_guard"

#: Start of every denial reason; a denied call's tool_result carries it.
MARKER = "[메인 직접 호출]"

AGENT_TOOLS = frozenset({"Agent", "Task"})
NESTED_ENVS = ("SCA_VERIFY_NESTED",)

REASON = (
    MARKER + " 메인은 도구를 직접 부르지 않는다. 이 일을 맞는 작업자에게 Agent 로 맡긴다. "
    "작업자 : {workers}. 맞는 작업자가 없으면 handoff 에게 실행할 명령이나 도구와 기대 결과를 넘긴다. "
    "의존이 없는 일은 한 응답에 Agent 호출을 함께 낸다"
)

IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic"})
#: JSON list of the image files saved for the current request; blank when it has none.
ATTACHED_IMAGES_ENV = "SCA_ATTACHED_IMAGES"
#: Passes the worker brief guards as written.
IMAGE_BRIEF = (
    "\n이미지 판독은 lookup 에게 맡긴다. 지시문에 아래 세 줄을 그대로 넣는다 :\n"
    "target: {path}\n"
    "stop_condition: 이미지를 읽으면 멈춘다\n"
    "output_format: 화면 종류 한 줄, 보이는 글자 전문, 글자 외 시각 요소, 판독 불가 부분"
)

#: Denial once the agent cap is reached: no worker can be called, so the main
#: finishes from the evidence it has instead of searching on its own.
CAPPED_REASON = (
    MARKER + " 이번 요청은 {cap} 상한({detail})에 이미 도달해 작업자를 더 부를 수 없고 "
    "메인은 도구를 직접 부르지 않는다. "
    "직접 조회하지 말고 지금까지 확보한 근거만으로 최종 답을 바로 쓴다. 확인하지 못한 부분은 답에 미확인으로 적는다."
)


def _is_image(path: str) -> bool:
    return Path(path).suffix.lower() in IMAGE_SUFFIXES


def attached_images_value(files: Iterable[Mapping[str, Any]]) -> str:
    """The ATTACHED_IMAGES_ENV value for a request carrying ``files``."""
    paths = [str(f["local_path"]) for f in files if f.get("local_path")]
    images = [path for path in paths if _is_image(path)]
    return json.dumps(images, ensure_ascii=False) if images else ""


def _attached_image_read(call: hookkit.Call) -> bool:
    """A Read of an image saved for this request.

    The listed path was resolved when the file was saved and is not resolved
    again, so a file later swapped for a symlink no longer matches. Dot
    segments are refused: the tool may collapse them before following links.
    """
    path = call.tool_input.get("file_path")
    if call.tool_name != "Read" or not isinstance(path, str):
        return False
    if not os.path.isabs(path) or os.path.normpath(path) != path:
        return False
    try:
        listed = json.loads(call.env.get(ATTACHED_IMAGES_ENV) or "[]")
    except ValueError:
        return False
    return isinstance(listed, list) and _is_image(path) and os.path.realpath(path) in listed


def _image_brief(call: hookkit.Call, workers: str) -> str:
    """Ready-made lookup brief for a denied image Read; empty for any other call."""
    path = str(call.tool_input.get("file_path") or "")
    image = call.tool_name == "Read" and _is_image(path)
    if not image or "lookup" not in workers.split(", "):
        return ""
    return IMAGE_BRIEF.format(path=path)


def _workers(raw: str) -> str:
    names = [name.strip() for name in raw.split(",") if name.strip() and name.strip() != "1"]
    return ", ".join(names) or "handoff"


def _lite_read(call: hookkit.Call) -> bool:
    """A read call of an unpromoted lite turn, within the lite tool limit.

    lite_counter runs first and has counted this call, so the call over the
    limit already finds the plan promoted and takes the normal path.
    """
    if lite_counter.lite_plan(call) is None:
        return False
    if call.tool_name == "Bash":
        read = lite_counter.bash_read_only(str(call.tool_input.get("command") or ""))
    else:
        read = call.tool_name in lite_counter.READ_TOOLS
    change = lite_counter.change_target(call) is not None
    return read and lite.read_count(lite_counter.turn_id(call))["tool"] <= lite.tool_limit(change)


def _change_call(call: hookkit.Call) -> bool:
    """On a single-change turn: Read or Edit of the target itself, or the one loader-parse Bash line."""
    target = lite_counter.change_target(call)
    if target is None or lite.read_count(lite_counter.turn_id(call))["tool"] > lite_change.CHANGE_TOOL_LIMIT:
        return False
    if call.tool_name == "Bash":
        command = str(call.tool_input.get("command") or "")
        return lite_change.is_verify_command(command, target) and not lite_counter.bash_writes(command)
    return lite_change.touches_target(call.tool_name, call.tool_input, target, lite_counter.cwd_of(call))


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    env = call.env
    if not plan_gate.delegation_from_env(dict(env)) or any(env.get(name) for name in NESTED_ENVS):
        return None
    if call.data.get("agent_id") or call.tool_name in AGENT_TOOLS:
        return None
    if _attached_image_read(call) or _lite_read(call) or _change_call(call):
        return None
    capped = agent_cap.reached(call)
    if capped is not None:
        cap, detail, in_reserve, _ = capped
        reason = CAPPED_REASON.format(cap=cap, detail=detail)
        if not in_reserve:
            reason += " " + agent_cap.CONTINUE_NOTE
        return hookkit.GuardResult(deny=reason, rule_id="main_direct", match=call.tool_name)
    workers = _workers(str(env.get(plan_gate.AGENT_DELEGATION_ENV, "")))
    reason = REASON.format(workers=workers)
    target = lite_counter.change_target(call)
    if target is not None:
        reason += lite_change.DIRECT_REASON_TAIL.format(
            path=lite_change.resolve(target.path), command=lite_change.verify_command(target),
        )
    reason += _image_brief(call, workers)
    return hookkit.GuardResult(deny=reason, rule_id="main_direct", match=call.tool_name)


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
