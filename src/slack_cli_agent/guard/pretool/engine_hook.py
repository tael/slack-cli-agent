"""PreToolUse hook for the engines whose hooks speak another dialect: codex and agy.

claude gets the whole dispatcher (dispatch.py). codex and agy have no
transcript the plan guards could read and no Agent tool, so only the guards
that judge a single call on its own run here: the profile edit, payment
secret and credential read guards. The guard modules are the ones dispatch.py
runs; this file only translates the call into the shape they read and the
refusal back into the engine's own reply.

* codex sends ``tool_name`` and ``tool_input`` like claude does. Shell calls
  arrive as ``Bash`` and need no translation; ``apply_patch`` carries the
  whole patch in ``tool_input.command`` and is read as one edit per file.
* agy sends ``toolCall.name`` and ``toolCall.args`` with its own tool names
  and argument keys, so each call is read as the claude tool that does the
  same thing. A tool agy has that claude has no twin for is read by its path
  argument alone.

A hook that cannot read its payload lets the call run, like every guard hook
here. Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.pretool import dispatch
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.pretool import dispatch

HOOK_SCRIPT = Path(__file__).resolve()

#: The dispatcher entries that run for these engines, by guard name. Their
#: modules and order come from dispatch.ORDER, so a guard is never listed twice.
GUARD_NAMES = ("profile_edit_guard", "payment_secret_guard", "credential_read_guard")

_AGY_SHELL = "run_command"
_AGY_READ = frozenset({"read_file", "view_file", "grep_search", "find_by_name", "list_dir"})
_AGY_WRITE = frozenset({"write_file", "write_to_file"})
_AGY_EDIT = frozenset({
    "edit_file", "replace_file_content", "multi_replace_file_content", "sed_file", "notebook_edit",
})
_AGY_PATH_KEYS = ("Path", "AbsolutePath", "TargetFile", "SearchPath", "File", "Directory")
_PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$", re.MULTILINE)

ToolCallShape = tuple[str, dict[str, Any]]


def guards() -> list[hookkit.Guard]:
    return [g for g in dispatch.guards() if g.name in GUARD_NAMES]


def _agy_path(args: Mapping[str, Any]) -> str:
    for key in _AGY_PATH_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _agy_text(args: Mapping[str, Any], path: str) -> str:
    return "\n".join(v for v in args.values() if isinstance(v, str) and v != path)


def _agy_calls(call: Mapping[str, Any]) -> list[ToolCallShape]:
    name = str(call.get("name") or "")
    raw = call.get("args")
    args: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    if name == _AGY_SHELL:
        return [("Bash", {"command": str(args.get("CommandLine") or "")})]
    path = _agy_path(args)
    if name in _AGY_WRITE:
        return [("Write", {"file_path": path, "content": _agy_text(args, path)})]
    if name in _AGY_EDIT:
        return [("Edit", {"file_path": path, "new_string": _agy_text(args, path)})]
    if name in _AGY_READ or path:
        return [("Read", {"file_path": path})]
    return []


def _patch_calls(command: str) -> list[ToolCallShape]:
    paths = _PATCH_FILE.findall(command)
    return [("Edit", {"file_path": path, "new_string": command}) for path in paths]


def translate(data: Mapping[str, Any]) -> list[ToolCallShape]:
    """The claude-shaped calls one engine payload stands for, in order."""
    agy = data.get("toolCall")
    if isinstance(agy, Mapping):
        return _agy_calls(agy)
    name = str(data.get("tool_name") or "")
    raw = data.get("tool_input")
    tool_input = dict(raw) if isinstance(raw, Mapping) else {}
    if name == "apply_patch":
        return _patch_calls(str(tool_input.get("command") or ""))
    return [(name, tool_input)]


def _denial(reply: Mapping[str, Any]) -> str:
    out = reply.get("hookSpecificOutput")
    if isinstance(out, Mapping) and out.get("permissionDecision") == "deny":
        return str(out.get("permissionDecisionReason") or "")
    return ""


def decide(data: Mapping[str, Any]) -> str:
    """The refusal reason for this payload, or "" when every call may run."""
    shared = dict(data)
    for name, tool_input in translate(data):
        call = hookkit.Call({**shared, "tool_name": name, "tool_input": tool_input})
        reply = hookkit.run_guards(guards(), call)
        reason = _denial(reply) if reply else ""
        if reason:
            return reason
    return ""


def reply_for(data: Mapping[str, Any], reason: str) -> dict[str, Any]:
    """The refusal in the dialect of the engine that sent ``data``."""
    if isinstance(data.get("toolCall"), Mapping):
        return {"decision": "deny", "reason": reason}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }


def main(argv: list[str]) -> int:
    try:
        data = json.load(sys.stdin)
    except (OSError, ValueError):
        return 0
    if not isinstance(data, dict):
        return 0
    reason = decide(data)
    if reason:
        print(json.dumps(reply_for(data, reason), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
