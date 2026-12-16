"""Turns the argv of a `claude -p` turn into the argv of an interactive turn."""

from __future__ import annotations

import json
import shlex
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from slack_cli_agent.engine.claude_interactive.stop_shim import RECORDED_EVENTS

SHIM_MODULE = "slack_cli_agent.engine.claude_interactive.stop_shim"
SHIM_TIMEOUT_S = 10
SPAWN_EVENT = "PreToolUse"
SPAWN_TOOL = "Agent"
PROMPT_SEPARATOR = "--"


class InteractiveArgvError(ValueError):
    """The -p argv lacks something the interactive form needs; run -p instead."""


def shim_command(shim_python: str, turn_dir: Path) -> str:
    return shlex.join([shim_python, "-m", SHIM_MODULE, str(turn_dir)])


def _flag_value_index(argv: Sequence[str], flag: str) -> int:
    limit = argv.index(PROMPT_SEPARATOR) if PROMPT_SEPARATOR in argv else len(argv)
    for index in range(limit - 1):
        if argv[index] == flag:
            return index
    raise InteractiveArgvError(f"인자에 {flag} 가 없다")


def session_id_of(cmd: Sequence[str]) -> str:
    """The id after --session-id or --resume."""
    for flag in ("--session-id", "--resume"):
        try:
            return cmd[_flag_value_index(cmd, flag) + 1]
        except InteractiveArgvError:
            continue
    raise InteractiveArgvError("인자에 --session-id 도 --resume 도 없다")


def _merged_settings(raw: str, shim: str) -> str:
    try:
        settings: Any = json.loads(raw)
    except json.JSONDecodeError as error:
        raise InteractiveArgvError("--settings 값이 JSON 이 아니다") from error
    if not isinstance(settings, dict):
        raise InteractiveArgvError("--settings 값이 JSON 객체가 아니다")
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise InteractiveArgvError("--settings 의 hooks 가 객체가 아니다")
    entry = {"hooks": [{"type": "command", "command": shim, "timeout": SHIM_TIMEOUT_S}]}
    for event in RECORDED_EVENTS:
        existing = hooks.setdefault(event, [])
        if not isinstance(existing, list):
            raise InteractiveArgvError(f"--settings 의 hooks.{event} 가 목록이 아니다")
        existing.append(entry)
    # Agent calls only: completion reads teammate spawns (tool_input.name) from them.
    pre_tool = hooks.setdefault(SPAWN_EVENT, [])
    if not isinstance(pre_tool, list):
        raise InteractiveArgvError(f"--settings 의 hooks.{SPAWN_EVENT} 가 목록이 아니다")
    pre_tool.append({"matcher": SPAWN_TOOL, **entry})
    return json.dumps(settings, ensure_ascii=False)


TEAM_HINT = (
    "에이전트 팀을 쓸 수 있다. 팀원은 Agent 도구에 name 파라미터를 주어 띄우고"
    "(subagent_type 은 선택), 결과는 팀원 메시지로 돌아온다."
)
APPEND_PROMPT_FLAG = "--append-system-prompt"


def _with_team_hint(argv: list[str], head_len: int) -> None:
    """Appends TEAM_HINT to the --append-system-prompt value, when the -p argv has one."""
    for index in range(head_len - 1):
        if argv[index] == APPEND_PROMPT_FLAG:
            argv[index + 1] = f"{argv[index + 1]}\n{TEAM_HINT}"
            return


def to_interactive_argv(cmd: list[str], turn_dir: Path, shim_python: str) -> list[str]:
    """argv without -p and --output-format, with the shim hooks appended to --settings."""
    argv = list(cmd)
    limit = argv.index(PROMPT_SEPARATOR) if PROMPT_SEPARATOR in argv else len(argv)
    head = argv[:limit]
    if "-p" not in head:
        raise InteractiveArgvError("인자에 -p 가 없다")
    format_index = _flag_value_index(head, "--output-format")
    settings_index = _flag_value_index(head, "--settings") + 1
    if settings_index >= len(argv):
        raise InteractiveArgvError("--settings 에 값이 없다")
    argv[settings_index] = _merged_settings(argv[settings_index], shim_command(shim_python, turn_dir))
    _with_team_hint(argv, limit)
    drop = {head.index("-p"), format_index, format_index + 1}
    return [item for index, item in enumerate(argv) if index not in drop]
