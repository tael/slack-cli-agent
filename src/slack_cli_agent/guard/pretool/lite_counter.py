"""PreToolUse guard: counts a lite turn's main-session calls and promotes it.

Only while the lite gate is open and the turn's plan is still lite. Every main
call bumps the tool count, an Agent/Task call the worker count, a repo write
the write count. When lite.should_promote names a reason the plan file is
rewritten as a pending branch, so the later guards and the Stop hook treat the
turn as a normal one. This guard never denies.

Also holds the shell-line readers main_direct_guard shares: a conservative
read-only check and a repo-write check.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit, lite, lite_change, plan_agent
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.pretool.agent_cap import plan_started
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit, lite, lite_change, plan_agent
    from slack_cli_agent.guard.delegation import AGENT_TOOLS
    from slack_cli_agent.guard.pretool.agent_cap import plan_started

HOOK_SCRIPT = Path(__file__).resolve()
NAME = "lite_counter"

NESTED_ENVS = ("SCA_VERIFY_NESTED",)
READ_TOOLS = frozenset({"Read", "Grep", "Glob"})
WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})

READ_HEADS = frozenset({"ls", "cat", "head", "tail", "grep", "rg", "wc", "jq"})
GIT_READS = frozenset({"log", "show", "status", "diff"})
GH_READS = frozenset({"view", "checks"})
GIT_WRITES = frozenset({
    "commit", "push", "add", "rm", "mv", "reset", "merge", "rebase", "apply", "cherry-pick", "restore", "stash",
})
WRITE_HEADS = frozenset({"rm", "mv", "cp", "tee", "mkdir", "touch", "chmod", "ln", "rmdir"})

_REDIRECT = re.compile(r"^(?:\d*|&)>>?(.*)$")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def turn_id(call: hookkit.Call) -> str:
    """The turn the counts belong to; same fallback as finish_hook's shadow row."""
    return str(call.env.get("TURN_ID") or call.data.get("transcript_path") or "")


def lite_plan(call: hookkit.Call) -> dict[str, Any] | None:
    """The plan file when this is a main call of a lite turn with the gate open."""
    transcript = call.data.get("transcript_path")
    if not transcript or call.data.get("agent_id") or any(call.env.get(n) for n in NESTED_ENVS):
        return None
    try:
        plan = json.loads(lite.plan_file(str(transcript)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return plan if lite.is_lite(plan) and lite.path_open(plan, call.env) else None


def change_target(call: hookkit.Call, plan: dict[str, Any] | None = None) -> lite_change.Target | None:
    """The single-change target when this main call belongs to such a turn."""
    plan = plan if plan is not None else lite_plan(call)
    return lite_change.change_target(plan, call.env)


def cwd_of(call: hookkit.Call) -> str:
    return str(call.data.get("cwd") or "")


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


def _segment_read_only(segment: str) -> bool:
    if "`" in segment or "$(" in segment or _redirects_to_file(segment):
        return False
    words = hookkit.words(segment)
    if words and _ASSIGNMENT.match(words[0]):
        return False
    parsed = _head_and_rest(segment)
    if parsed is None:
        return True
    head, rest = parsed
    if head in READ_HEADS:
        return True
    if head == "git":
        sub, args = _subcommand(rest)
        return sub in GIT_READS and not any(a.startswith("--output") for a in args)
    if head == "gh":
        return len(rest) >= 2 and rest[0] == "pr" and rest[1] in GH_READS
    return False


def bash_read_only(command: str) -> bool:
    """True when every command of the line is on the read allow list and nothing writes a file."""
    segments = hookkit.split_segments(hookkit.strip_heredocs(command))
    if "<<" in command and not segments:
        return False
    return bool(segments) and all(_segment_read_only(s) for s in segments)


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
        if head == "git" and _subcommand(rest)[0] in GIT_WRITES:
            return True
    return False


def is_write_call(tool_name: str, tool_input: Mapping[str, Any]) -> bool:
    if tool_name in WRITE_TOOLS:
        return True
    return tool_name == "Bash" and bash_writes(str(tool_input.get("command") or ""))


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    plan = lite_plan(call)
    if plan is None:
        return None
    tid = turn_id(call)
    target = change_target(call, plan)
    edited = target is not None and lite.read_count(tid)["edit"] > 0
    verifying = target is not None and lite_change.is_verification(
        call.tool_name, call.tool_input, target, cwd_of(call), edited,
    ) and not bash_writes(str(call.tool_input.get("command") or ""))
    tools = lite.read_count(tid)["tool"] if verifying else lite.bump_count(tid, "tool")
    is_worker = call.tool_name in AGENT_TOOLS and not plan_agent.is_planner_call(call.tool_name, call.tool_input)
    workers = lite.bump_count(tid, "worker") if is_worker else lite.read_count(tid)["worker"]
    wrote = is_write_call(call.tool_name, call.tool_input)
    if wrote and target and lite_change.is_target_edit(call.tool_name, call.tool_input, target, cwd_of(call)):
        wrote = False
        lite.bump_count(tid, "edit")
    if wrote:
        lite.bump_count(tid, "write")
    started = plan_started(plan)
    elapsed = max(time.time() - started, 0.0) if started is not None else 0.0
    reason = lite.should_promote(tools, workers, wrote, elapsed, change=target is not None)
    if reason:
        lite.promote_state(str(call.data["transcript_path"]), reason)
        hookkit._log(call, NAME, "promote", reason)
    return None


def main(argv: list[str]) -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
