"""PreToolUse guard: on a delegating turn the main calls only workers.

When the engine set AGENT_DELEGATION, every tool call the main makes other
than Agent or Task is denied, except a Read of an
image attached to the current request and, on a single-loop turn
(guard/main_direct), the tools the turn's workers hold. A worker's own calls
(hook input carries agent_id) and the nested verifier session
are skipped. Past the time cap, a file write the model began before it is
still saved, and a background launch begun before it still starts. The main
cannot simply be given ``--tools Agent``: Claude Code then refuses to start
workers with zero tools.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import fnmatch
import json
import os
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit, main_direct
    from slack_cli_agent.guard.delegation import AGENT_DELEGATION_ENV, AGENT_TOOLS, delegation_from_env
    from slack_cli_agent.guard.pretool import agent_cap
    from slack_cli_agent.reliability.watchresult import is_background_launch
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, main_direct
    from slack_cli_agent.guard.delegation import AGENT_DELEGATION_ENV, AGENT_TOOLS, delegation_from_env
    from slack_cli_agent.guard.pretool import agent_cap
    from slack_cli_agent.reliability.watchresult import is_background_launch

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "main_direct_guard"

#: Start of every denial reason; a denied call's tool_result carries it.
MARKER = "[메인 직접 호출]"

NESTED_ENVS = ("SCA_VERIFY_NESTED",)

REASON = (
    MARKER + " 메인은 도구를 직접 부르지 않는다. 이 일을 맞는 작업자에게 Agent 로 맡긴다. "
    "작업자 : {workers}. 맞는 작업자가 없으면 handoff 에게 실행할 명령이나 도구와 기대 결과를 넘긴다. "
    "의존이 없는 일은 한 응답에 Agent 호출을 함께 낸다"
)

IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic"})
#: Calls that only save what the model already wrote and run nothing.
SAVING_TOOLS = frozenset({"Write", "Edit"})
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


#: The same two denials on a single-loop turn, where the main calls what the workers hold.
DIRECT_REASON = (
    MARKER + " 이 도구는 이 턴의 작업자에게 없어 메인도 부를 수 없다. "
    "작업자({workers})가 가진 다른 도구로 하고, 그것으로 안 되면 이 턴 권한 밖이라고 답에 적는다"
)
DIRECT_CAPPED_REASON = (
    MARKER + " 이번 요청은 {cap} 상한({detail})에 이미 도달해 도구와 작업자 호출을 더 할 수 없다. "
    "지금까지 확보한 근거만으로 최종 답을 바로 쓴다. 확인하지 못한 부분은 답에 미확인으로 적는다."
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


def allows(env: Mapping[str, Any], name: str) -> bool:
    """The main may make this call itself: a single-loop turn and a tool one of its workers holds."""
    tools = main_direct.worker_tools(env)
    held = name == main_direct.SCHEMA_TOOL or any(fnmatch.fnmatchcase(name, pattern) for pattern in tools)
    return bool(tools) and held


def _returns_at_once(call: hookkit.Call) -> bool:
    """A file write, or a launch of the background block: neither holds the turn."""
    if call.tool_name in SAVING_TOOLS:
        return True
    return call.tool_name == "Bash" and is_background_launch(str(call.tool_input.get("command") or ""))


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    env = call.env
    if not delegation_from_env(dict(env)) or any(env.get(name) for name in NESTED_ENVS):
        return None
    if call.data.get("agent_id") or call.tool_name in AGENT_TOOLS:
        return None
    if _attached_image_read(call):
        return None
    single_loop = main_direct.enabled(env)
    capped = agent_cap.reached(call)
    if capped is not None:
        cap, detail, in_reserve, _ = capped
        # Refusing what was written in time would only make the next turn write it again.
        quick = cap == agent_cap.ELAPSED_CAP and _returns_at_once(call)
        if quick and allows(env, call.tool_name) and agent_cap.begun_in_time(call):
            return None
        reason = (DIRECT_CAPPED_REASON if single_loop else CAPPED_REASON).format(cap=cap, detail=detail)
        if not in_reserve:
            reason += " " + agent_cap.CONTINUE_NOTE
        return hookkit.GuardResult(deny=reason, rule_id="main_direct", match=call.tool_name)
    if allows(env, call.tool_name):
        return None
    workers = _workers(str(env.get(AGENT_DELEGATION_ENV, "")))
    reason = (DIRECT_REASON if single_loop else REASON).format(workers=workers)
    reason += _image_brief(call, workers)
    return hookkit.GuardResult(deny=reason, rule_id="main_direct", match=call.tool_name)


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
