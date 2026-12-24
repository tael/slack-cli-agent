"""Whether a tool call writes: an edit tool, or a shell line that commits, redirects, removes or moves."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from slack_cli_agent.guard import hookkit

WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
GIT_WRITES = frozenset({
    "commit", "push", "add", "rm", "mv", "reset", "merge", "rebase", "apply", "cherry-pick", "restore", "stash",
})
WRITE_HEADS = frozenset({"rm", "mv", "cp", "tee", "mkdir", "touch", "chmod", "ln", "rmdir"})

_REDIRECT = re.compile(r"^(?:\d*|&)>>?(.*)$")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _head_and_rest(segment: str) -> tuple[str, list[str]] | None:
    words = hookkit.words(segment)
    while words and _ASSIGNMENT.match(words[0]):
        words = words[1:]
    if not words:
        return None
    return words[0].strip("\"'").rsplit("/", 1)[-1], words[1:]


def _redirects_to_file(segment: str) -> bool:
    """An output redirect to a file; ``2>&1`` and ``/dev/null`` are not."""
    tokens = segment.split()
    for i, token in enumerate(tokens):
        m = _REDIRECT.match(token)
        if not m:
            continue
        target = m.group(1) or (tokens[i + 1] if i + 1 < len(tokens) else "")
        if not target.startswith("&") and target.strip("\"'") != "/dev/null":
            return True
    return False


def _subcommand(args: list[str]) -> tuple[str, list[str]]:
    rest = list(args)
    while rest and rest[0].startswith("-"):
        rest = rest[2:] if rest[0] in ("-C", "-c") else rest[1:]
    return (rest[0], rest[1:]) if rest else ("", [])


def _git_writes(args: list[str]) -> bool:
    name, rest = _subcommand(args)
    if name == "stash" and rest[:1] in (["list"], ["show"]):
        return False
    return name in GIT_WRITES


def bash_writes(command: str) -> bool:
    """True when the line commits, pushes, redirects to a file, removes or moves something."""
    for segment in hookkit.split_segments(hookkit.strip_heredocs(command)):
        if _redirects_to_file(segment):
            return True
        parsed = _head_and_rest(segment)
        if parsed is None:
            continue
        head, rest = parsed
        if head in WRITE_HEADS or (head == "sed" and any(a.startswith("-i") for a in rest)):
            return True
        if head == "git" and _git_writes(rest):
            return True
    return False


def is_write_call(tool_name: str, tool_input: Mapping[str, Any]) -> bool:
    if tool_name in WRITE_TOOLS:
        return True
    return tool_name == "Bash" and bash_writes(str(tool_input.get("command") or ""))
