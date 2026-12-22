"""Turns the argv of a `claude -p` turn into the argv of an interactive turn."""

from __future__ import annotations

import json
import shlex
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from slack_cli_agent.engine.claude_interactive.stop_shim import RECORDED_EVENTS
from slack_cli_agent.engine.guard_hooks import FINISH_HOOK_TIMEOUT_SEC
from slack_cli_agent.guard import finish_hook

SHIM_MODULE = "slack_cli_agent.engine.claude_interactive.stop_shim"
SHIM_TIMEOUT_S = 10
FINISH_HOOK_SCRIPT_NAME = finish_hook.HOOK_SCRIPT.name
SPAWN_EVENT = "PreToolUse"
SPAWN_TOOL = "Agent"
PROMPT_SEPARATOR = "--"
ADD_DIR_FLAG = "--add-dir"
#: The settings counterpart of --add-dir. The flag makes the TUI ask "Yes, add it" once per directory,
#: and every dialog delays startup.
ADDITIONAL_DIRS_KEY = "additionalDirectories"


class InteractiveArgvError(ValueError):
    """The -p argv lacks something the interactive form needs; run -p instead."""


def finish_hook_timeout_s(cmd: Sequence[str]) -> float | None:
    """The timeout of the finish-review Stop hook in the -p argv's --settings, None when it is not registered."""
    try:
        settings: Any = json.loads(cmd[_flag_value_index(cmd, "--settings") + 1])
        entries = settings["hooks"]["Stop"]
        for entry in entries:
            for hook in entry["hooks"]:
                if FINISH_HOOK_SCRIPT_NAME in str(hook.get("command")):
                    return float(hook.get("timeout") or FINISH_HOOK_TIMEOUT_SEC)
    except (InteractiveArgvError, IndexError, KeyError, TypeError, ValueError, AttributeError):
        return None
    return None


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


def _merged_settings(raw: str, shim: str, extra_dirs: Sequence[str] = ()) -> str:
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
    if extra_dirs:
        _add_directories(settings, extra_dirs)
    return json.dumps(settings, ensure_ascii=False)


def _add_directories(settings: dict[str, Any], dirs: Sequence[str]) -> None:
    permissions = settings.setdefault("permissions", {})
    if not isinstance(permissions, dict):
        raise InteractiveArgvError("--settings 의 permissions 가 객체가 아니다")
    existing = permissions.setdefault(ADDITIONAL_DIRS_KEY, [])
    if not isinstance(existing, list):
        raise InteractiveArgvError(f"--settings 의 permissions.{ADDITIONAL_DIRS_KEY} 가 목록이 아니다")
    existing.extend(path for path in dirs if path not in existing)


def _split_add_dirs(argv: list[str], limit: int) -> tuple[list[str], set[int]]:
    """The values of the `--add-dir X` pairs before the prompt separator, and the indexes of those pairs."""
    dirs: list[str] = []
    drop: set[int] = set()
    for index in range(limit - 1):
        if argv[index] == ADD_DIR_FLAG and index not in drop:
            dirs.append(argv[index + 1])
            drop.update((index, index + 1))
    return dirs, drop


TEAM_HINT = (
    "에이전트 팀을 쓸 수 있다. 팀원은 Agent 도구에 name 파라미터를 주어 띄우고"
    "(subagent_type 은 선택), 결과는 팀원 메시지로 돌아온다."
)
APPEND_PROMPT_FLAG = "--append-system-prompt"
SYSTEM_PROMPT_FLAGS = (APPEND_PROMPT_FLAG, "--system-prompt")


def _with_team_hint(argv: list[str], head_len: int) -> None:
    """Appends TEAM_HINT to the system prompt value (either flag), when the -p argv has one."""
    for index in range(head_len - 1):
        if argv[index] in SYSTEM_PROMPT_FLAGS:
            argv[index + 1] = f"{argv[index + 1]}\n{TEAM_HINT}"
            return


def to_interactive_argv(cmd: list[str], turn_dir: Path, shim_python: str) -> list[str]:
    """argv without -p and --output-format, with the shim hooks appended to --settings.

    `--add-dir X` pairs move into `permissions.additionalDirectories` of --settings so the TUI starts without
    asking about each directory.
    """
    argv = list(cmd)
    limit = argv.index(PROMPT_SEPARATOR) if PROMPT_SEPARATOR in argv else len(argv)
    head = argv[:limit]
    if "-p" not in head:
        raise InteractiveArgvError("인자에 -p 가 없다")
    format_index = _flag_value_index(head, "--output-format")
    settings_index = _flag_value_index(head, "--settings") + 1
    if settings_index >= len(argv):
        raise InteractiveArgvError("--settings 에 값이 없다")
    dirs, dir_pairs = _split_add_dirs(argv, limit)
    argv[settings_index] = _merged_settings(argv[settings_index], shim_command(shim_python, turn_dir), dirs)
    _with_team_hint(argv, limit)
    drop = {head.index("-p"), format_index, format_index + 1} | dir_pairs
    return [item for index, item in enumerate(argv) if index not in drop]
