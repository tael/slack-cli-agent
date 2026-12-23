"""Single-change lite path: one allowlisted config file edited by the main itself.

The planner may tag a lite plan with ``change: {target: <id>}`` when the request
is a small value change in one allowlisted file. The turn then skips the planner
round trip and the model review: the main reads the target, edits it, reads it
again and runs one loader parse, and the Stop hook checks that this happened.

Two env vars drive it, both set by the pipeline for owner-tier turns only:
SCA_LITE_CHANGE_OPEN ("1") and SCA_LITE_CHANGE_TARGETS (JSON
``{id: {"path": ..., "python": ...}}``). With either missing every function here
answers "not a change turn", so the old behaviour stays.

Standard library only; lite.py imports this module, never the other way round.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from slack_cli_agent.guard.process_group import run_in_group

CHANGE_OPEN_ENV = "SCA_LITE_CHANGE_OPEN"
CHANGE_TARGETS_ENV = "SCA_LITE_CHANGE_TARGETS"
#: Tiers that get the path; the pipeline sets the env only for these.
OWNER_TIERS = frozenset({"owner_trusted", "owner"})

#: Pre-edit locating reads plus the edit itself. The re-read of the target and the loader parse after
#: the edit are the mandated verification and are not counted.
CHANGE_TOOL_LIMIT = 8
CHANGE_ELAPSED_LIMIT_SEC = 90
VERIFY_OK_TOKEN = "LITE_CHANGE_OK"
VERIFY_TIMEOUT_SEC = 20.0
EDIT_TOOLS = frozenset({"Edit", "MultiEdit"})
FILE_TOOLS = frozenset({"Read", *EDIT_TOOLS})
#: What the planner is told about each allowlisted id.
TARGET_NOTES = {"channels.json": "채널 ID 를 키로 한 채널별 설정 파일"}
#: The one worker a single-change turn may call, once: it reads, edits and re-reads the target.
CHANGE_WORKERS = frozenset({"handoff", "coder"})
CHANGE_WORKER_LIMIT = 1

REQUEST_MARKER = "\n[요청]\n"
PLANNER_SECTION = (
    "[단건 설정 변경] 요청이 아래 허용 파일 하나의 값을 바꾸라는 단건 변경(키 1-3개)이고 원인 조사를 묻지 않았으면 "
    "type 을 lite 로 하고 change 에 {{\"target\": 파일 id}} 를 적는다. "
    "원인을 물었거나 조회·확인만 요청했거나 허용 파일이 아니거나 "
    "파일이 둘 이상이면 change 를 쓰지 않는다. branches 는 비우거나 변경과 검증을 한 갈래로 적는다\n"
    "[허용 파일]\n{files}\n"
)
SCOPE_MARKER = "[계획 밖 작업자]"
SCOPE_NEXT = (
    "다음 응답에 Agent(subagent_type=\"handoff\") 하나만 낸다. 지시문에 대상 파일 {path}, 바꿀 키와 값, "
    "수정 뒤 같은 파일을 다시 읽어 바꾼 키의 이전·이후 값을 반환하라는 말을 적는다. 작업자가 돌아오면 메인이 "
    "아래 명령 한 줄만 실행해 {token} 를 확인하고 답한다. 작업자 없이 하려면 메인이 대상 파일을 Read, Edit 로 고친다.\n"
    "명령 : {command}"
)
SCOPE_WRONG_TYPE = (
    SCOPE_MARKER + " 이 요청은 단건 설정 변경이다. 작업자는 handoff 한 번만 부르고 analyst, verifier, probe, lookup 은 "
    "부르지 않는다. " + SCOPE_NEXT
)
SCOPE_THIN_BRIEF = (
    SCOPE_MARKER + " 작업자 지시문에 대상 파일 경로({path})가 없다. 대상과 바꿀 값을 적어 다시 낸다. " + SCOPE_NEXT
)
SCOPE_USED = (
    SCOPE_MARKER + " 이 요청의 작업자 호출은 이미 한 번 썼다. 새 작업자를 부르지 않는다. 작업자 보고가 수정 완료이면 "
    "메인이 아래 명령 한 줄을 실행해 {token} 를 확인하고 답한다. 수정이 안 됐으면 메인이 대상 파일을 Read, Edit 로 "
    "직접 고친 뒤 같은 명령으로 확인한다.\n명령 : {command}"
)
DIRECT_REASON_TAIL = (
    " 단건 설정 변경 턴이라 메인이 부르는 것은 대상 파일 {path} 의 Read, Edit 와 아래 로더 파싱 명령 한 줄뿐이다. "
    "다른 명령과 이어 붙이거나 고쳐 쓰지 않는다. 그 밖의 일은 handoff 한 번에 맡긴다.\n명령 : {command}"
)
BLOCK_REASON = (
    "[단건 변경 검증] 대상 파일을 고친 뒤 같은 파일을 다시 읽고 계획에 적힌 로더 파싱 명령을 실행해 "
    f"{VERIFY_OK_TOKEN} 가 출력된 것을 확인한 다음 답한다. 확인하지 못했으면 못 한 부분을 그대로 적는다"
)

#: A request that asks for a value change carries one of these; a pure lookup carries none.
_CHANGE_CUE = re.compile(
    r"바꿔|바꾸|바꿀|바꾼|바뀌|변경|수정|고쳐|고치|켜|꺼|끄|끌|올려|내려|추가|제거|지정|교체|전환|적용|설정해|설정을|설정으로"
)

_PYTHON_HEAD = re.compile(r"^\s*(?:\S*/)?python[\d.]*\s+-c\s")


class Target(NamedTuple):
    id: str
    path: str
    python: str


def change_open(env: Mapping[str, str] | None = None) -> bool:
    source = env if env is not None else os.environ
    return str(source.get(CHANGE_OPEN_ENV, "")).strip() == "1"


def targets(env: Mapping[str, str] | None = None) -> dict[str, Target]:
    """The allowlist the pipeline offered; {} when closed, unset or malformed."""
    source = env if env is not None else os.environ
    if not change_open(source):
        return {}
    try:
        raw = json.loads(str(source.get(CHANGE_TARGETS_ENV) or "{}"))
    except ValueError:
        return {}
    found: dict[str, Target] = {}
    for key, value in (raw if isinstance(raw, dict) else {}).items():
        if isinstance(value, dict) and isinstance(value.get("path"), str) and isinstance(value.get("python"), str):
            found[str(key)] = Target(str(key), value["path"], value["python"])
    return found


def env_for(open_: bool, paths: Mapping[str, Any], python: str) -> dict[str, str]:
    """The env the pipeline gives an owner turn; {} when the switch is off or nothing is allowlisted."""
    if not open_ or not paths:
        return {}
    listed = {
        key: {"path": str(path), "python": python}
        for key, path in paths.items() if "'" not in str(path) and '"' not in str(path)
    }
    if not listed:
        return {}
    return {CHANGE_OPEN_ENV: "1", CHANGE_TARGETS_ENV: json.dumps(listed, ensure_ascii=False)}


def planner_section(env: Mapping[str, str]) -> str:
    found = targets(env)
    if not found:
        return ""
    files = "\n".join(f"- {t.id} : {TARGET_NOTES.get(t.id, '허용된 설정 파일')}" for t in found.values())
    return PLANNER_SECTION.format(files=files)


def with_section(text: str, env: Mapping[str, str]) -> str:
    """The planner prompt with the change section before the request marker (at the end when absent)."""
    section = planner_section(env)
    if not section:
        return text
    head, marker, rest = text.partition(REQUEST_MARKER)
    return head.rstrip("\n") + "\n" + section + marker + rest


def with_schema(schema: dict[str, Any], env: Mapping[str, str]) -> dict[str, Any]:
    """The planner schema with the optional change object; unchanged when closed."""
    found = targets(env)
    if found:
        schema["properties"]["change"] = {
            "type": "object",
            "properties": {"target": {"type": "string", "enum": list(found)}},
            "required": ["target"],
        }
    return schema


def sanitize(plan: dict[str, Any]) -> None:
    """Drops a malformed change field; membership of the allowlist is settle()'s."""
    change = plan.get("change")
    if "change" in plan and not (isinstance(change, dict) and isinstance(change.get("target"), str)):
        del plan["change"]


def change_id(plan: Mapping[str, Any] | None) -> str:
    change = plan.get("change") if isinstance(plan, Mapping) else None
    target = change.get("target") if isinstance(change, Mapping) else None
    return target if isinstance(target, str) else ""


def is_change_plan(plan: Mapping[str, Any] | None) -> bool:
    """A lite plan that carries a change field, whatever the env says (render side)."""
    return isinstance(plan, Mapping) and plan.get("type") == "lite" and not plan.get("lite_promoted") and bool(
        change_id(plan)
    )


def change_target(plan: Mapping[str, Any] | None, env: Mapping[str, str] | None = None) -> Target | None:
    """The target of an unpromoted lite change plan while the path is open; None otherwise."""
    return targets(env).get(change_id(plan)) if is_change_plan(plan) else None


def asks_for_change(request: str) -> bool:
    return bool(_CHANGE_CUE.search(request))


def settle(
    plan: dict[str, Any], record: dict[str, Any], env: Mapping[str, str] | None = None, request: str = "",
) -> None:
    """Keeps the plan's change field only when the path is open, the plan is lite, the id is allowlisted
    and the request (when known) asks for a change rather than a lookup."""
    if "change" not in plan:
        return
    if plan.get("type") != "lite":
        reason = "유형"
    elif request and not asks_for_change(request):
        reason = "변경 요청 아님"
    elif not change_open(env):
        reason = "스위치 꺼짐"
    elif change_id(plan) not in targets(env):
        reason = "허용 밖 대상"
    else:
        return
    del plan["change"]
    record["lite_change_dropped"] = reason


def resolve(path: object, cwd: str = "") -> str:
    """A path with ~, relative parts and symlinks resolved, so two spellings of one file compare equal."""
    text = str(path or "")
    if not text:
        return ""
    expanded = os.path.expanduser(text)
    return os.path.realpath(expanded if os.path.isabs(expanded) else os.path.join(cwd or os.getcwd(), expanded))


def same_file(path: object, target: Target, cwd: str = "") -> bool:
    mine = resolve(path, cwd)
    return bool(mine) and mine == resolve(target.path)


def touches_target(tool_name: str, tool_input: Mapping[str, Any], target: Target, cwd: str = "") -> bool:
    """A Read, Edit or MultiEdit of the target file itself."""
    return tool_name in FILE_TOOLS and same_file(tool_input.get("file_path"), target, cwd)


def is_target_edit(tool_name: str, tool_input: Mapping[str, Any], target: Target, cwd: str = "") -> bool:
    return tool_name in EDIT_TOOLS and same_file(tool_input.get("file_path"), target, cwd)


def is_verification(
    tool_name: str, tool_input: Mapping[str, Any], target: Target, cwd: str = "", edited: bool = False,
) -> bool:
    """After the target edit: the re-read of the target or the loader-parse line, the mandated checks."""
    if not edited:
        return False
    if tool_name == "Read":
        return same_file(tool_input.get("file_path"), target, cwd)
    return tool_name == "Bash" and is_verify_command(str(tool_input.get("command") or ""), target)


def _verify_body(target: Target) -> str:
    return (
        "import json; from slack_cli_agent.config.channel import ChannelConfig; "
        f"d = json.load(open('{target.path}', encoding='utf-8')); "
        "[ChannelConfig.from_dict(k, v) for k, v in d.items() if isinstance(v, dict)]; "
        f"print('{VERIFY_OK_TOKEN}', len(d))"
    )


def verify_command(target: Target) -> str:
    """The one-line loader parse the main runs: every channel entry through ChannelConfig.from_dict."""
    return f'{target.python} -c "{_verify_body(target)}"'


def run_verify(target: Target) -> str:
    """Runs the loader parse here; "" when it passes, else the last error line."""
    done = run_in_group(
        [target.python, "-c", _verify_body(target)], input_text=None, timeout=VERIFY_TIMEOUT_SEC,
    )
    if done.returncode == 0 and VERIFY_OK_TOKEN in done.stdout:
        return ""
    lines = done.stderr.strip().splitlines()
    return lines[-1] if lines else f"종료 코드 {done.returncode}"


def parse_failed_reason(target: Target, error: str) -> str:
    return (
        f"[단건 변경 검증] 설정 파일 {target.path} 의 로더 파싱이 실패했다 : {error}\n"
        f"파일을 고친 뒤 아래 명령으로 {VERIFY_OK_TOKEN} 를 확인하고 답한다. 고치지 못했으면 그대로 적는다\n"
        f"명령 : {verify_command(target)}"
    )


def is_verify_command(command: str, target: Target) -> bool:
    """A python -c line that parses the target through ChannelConfig.from_dict and prints the token.

    The caller rules out shell writes; this only recognises the loader check."""
    if not _PYTHON_HEAD.match(command):
        return False
    shown = (target.path, resolve(target.path))
    return (
        "ChannelConfig" in command and "from_dict" in command and VERIFY_OK_TOKEN in command
        and any(path in command for path in shown)
    )


def guide_text(plan: Mapping[str, Any], env: Mapping[str, str] | None = None) -> str:
    """What the main is told for a change turn; "" when this is not one."""
    target = change_target(plan, env)
    if target is None:
        return ""
    return (
        "[단건 설정 변경] 이 요청은 설정 파일 하나의 값을 바꾸는 일이다. 작업자는 handoff 한 번만 쓴다.\n"
        f"- 대상 : {resolve(target.path)}\n"
        "- 원인 조사는 하지 않는다. 사용자가 원인을 물었을 때만 조사한다\n"
        "- 순서 : handoff 한 번에 대상 읽기, 필요한 키만 수정, 같은 파일 다시 읽기를 맡긴다. 지시문에 대상 경로, "
        "바꿀 키와 값, 반환할 것(바꾼 키의 이전·이후 값)을 적는다. 작업자가 돌아오면 아래 명령을 한 번 실행해 "
        "로더 파싱을 확인한다\n"
        "- analyst, verifier, probe, lookup 은 부르지 않고 작업자를 두 번 부르지 않는다. 이미 handoff 를 불렀으면 "
        "그 결과로 이어간다\n"
        "- 작업자 없이 하려면 메인이 Read 로 대상을 읽고, Edit 로 필요한 키만 고치고, 같은 파일을 Read 로 다시 읽고, "
        f"아래 명령을 실행한다. 수정 전 조회는 도구 {CHANGE_TOOL_LIMIT}회까지이고, 수정 뒤 재읽기와 파싱은 "
        "횟수에 넣지 않는다\n"
        f"- 로더 파싱 명령 : {verify_command(target)}\n"
        f"- {VERIFY_OK_TOKEN} 가 출력되면 바꾼 키와 값을 답한다. 이 안내는 내부 작업 순서이니 답변에 언급하지 않는다"
    )


def guide_delivered(plan: Mapping[str, Any]) -> bool:
    """True when a prestart delivery already handed the main this plan's guide.

    plan_prestart.settle returns the guide itself for a lite plan, and settle
    stamps the plan file with how it delivered. The plan block the gate injects
    next to it would carry the same text a second time. A promoted plan goes
    back to the normal path, where the block is the only carrier.
    """
    return bool(plan.get("delivery")) and is_change_plan(plan)


def names_target(prompt: object, target: Target) -> bool:
    """True when a worker brief names the target file by path or by file name."""
    text = str(prompt or "")
    return any(name and name in text for name in (target.path, resolve(target.path), os.path.basename(target.path)))


def scope_reason(
    subagent_type: object, prompt: object, target: Target, workers_so_far: int,
) -> str:
    """The deny text for a worker call on a change turn, or "" when the call may go on."""
    fill = {"path": resolve(target.path), "token": VERIFY_OK_TOKEN, "command": verify_command(target)}
    if workers_so_far >= CHANGE_WORKER_LIMIT:
        return SCOPE_USED.format(**fill)
    if subagent_type not in CHANGE_WORKERS:
        return SCOPE_WRONG_TYPE.format(**fill)
    if not names_target(prompt, target):
        return SCOPE_THIN_BRIEF.format(**fill)
    return ""


class _Call(NamedTuple):
    name: str
    input: Mapping[str, Any]
    result: str


def unverified(calls: Sequence[Any], target: Target, cwd: str = "") -> bool:
    """True when the turn edited the target but did not read it again and parse it with the loader afterwards.

    A turn that never edited the target has nothing to verify."""
    seen = [_Call(c.name, c.input, c.result) for c in calls]
    last = max((i for i, c in enumerate(seen) if is_target_edit(c.name, c.input, target, cwd)), default=-1)
    if last < 0:
        return False
    after = seen[last + 1 :]
    reread = any(c.name == "Read" and same_file(c.input.get("file_path"), target, cwd) for c in after)
    parsed = any(
        c.name == "Bash" and is_verify_command(str(c.input.get("command") or ""), target)
        and VERIFY_OK_TOKEN in c.result
        for c in after
    )
    return not (reread and parsed)
