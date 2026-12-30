"""How much a turn looked around before its first real action.

An action is an edit tool, a subagent call, an MCP call named after a write
verb, or a Bash line that writes, sends or runs a program. Lookups are the
rest: file and process listings, git and gh reads, HTTP GETs, inline python.

A lookup sent in the same response as the first action is not preparation,
since it added no model round trip. Two narrow kinds are counted on top:

repeated   the same tool with the same input again, before the first action
unrelated  a directory listing outside the paths the request names, when it
           names any, or a read of the bot's memory or past transcripts when
           the request does not ask about the past

Only counts and seconds leave this module, never tool input or result text.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.command_writes import is_write_call


def _names(text: str) -> frozenset[str]:
    return frozenset(text.split())


_LOOKUP_HEADS = _names(
    "[ [[ awk basename cat cd cmp column comm curl cut date df diff dig dirname du echo egrep env export "
    "false fd fgrep file find git gh grep head hostname id jq less ls lsof md5 mdfind mktemp nl pdftotext "
    "pgrep popd printenv printf ps pushd pwd read readlink realpath rg security sed set setopt shasum "
    "sleep sort source stat strings sw_vers tail test tr tree true type uname uniq unset uptime wait wc "
    "which who whoami xxd . :"
)
#: Programs that both read and act, with the subcommands that only read.
_LOOKUP_SUBCOMMANDS = {
    "crontab": {"-l"},
    "docker": {"ps", "logs", "inspect", "images"},
    "launchctl": {"getenv", "list", "print"},
    "plutil": {"-extract", "-lint", "-p"},
    "sqlite3": {"-readonly"},
}
_ABOUT_ITSELF = frozenset({"--help", "--version", "-V", "help", "version"})
_GIT_ACTIONS = frozenset({"checkout", "clone", "pull", "switch"})
_GH_LOOKUPS = frozenset({"checks", "diff", "list", "status", "view", "watch"})
_GH_FIELD_FLAGS = ("-f", "-F", "--field", "--raw-field", "--input")
_CURL_SEND_FLAGS = ("-d", "-F", "-T", "--data", "--form", "--json", "--upload-file")
_KEYWORDS = frozenset({"!", "(", "command", "do", "elif", "else", "if", "then", "time", "until", "while", "xargs", "{"})
_NO_COMMAND = frozenset({"break", "case", "continue", "done", "esac", "exit", "fi", "for", ")", "}"})
_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=")
_MCP_ACTIONS = _names(
    "add append archive click create delete drag edit execute fill insert move patch post press publish "
    "remove reply run schedule select send set submit type update upload write"
)

_LISTERS = frozenset({"fd", "find", "ls", "tree"})
#: A find that names what it looks for is a search, not a listing.
_NAMED_SEARCH = re.compile(r"\s-(?:i?name|i?path|i?regex)\b")
_PAST_RECORDS = re.compile(r"/memory(?:/|\b)|\bMEMORY\.md\b|/\.claude/projects\b|/transcripts?/")
_ASKS_ABOUT_PAST = re.compile(
    r"기억|메모리|기록|로그|세션|대화|지난|이전|memory|transcript|session|\blogs?\b", re.IGNORECASE)
_NAMED_PATH = re.compile(r"(?<![\w:/.~])(?:~/|/\w)[\w./-]*/[\w.-]*", re.ASCII)

Line = tuple[float, Mapping[str, Any]]


@dataclass(frozen=True)
class Prep:
    calls: int
    round_trips: int
    #: From the turn start to the first action, or to the last result without one.
    sec: float
    repeated: int
    unrelated: int
    #: False for a turn that only looked things up; the counts then cover all of it.
    acted: bool


@dataclass(frozen=True)
class _ToolCall:
    at: float
    response: str
    name: str
    given: Mapping[str, Any]
    cwd: str | None


def _command_words(segment: str) -> list[str]:
    words = hookkit.words(segment)
    while words and (words[0] in _KEYWORDS or _ASSIGNMENT.match(words[0])):
        words = words[1:]
    if words and words[0] == "timeout":
        words = [word for word in words[1:] if not word.startswith("-")][1:]
    return words


def _git_acts(args: Sequence[str]) -> bool:
    rest = list(args)
    while rest and rest[0].startswith("-"):
        rest = rest[2:] if rest[0] in ("-C", "-c") else rest[1:]
    return bool(rest) and (rest[0] in _GIT_ACTIONS or (rest[0] == "worktree" and rest[1:2] != ["list"]))


def _gh_acts(args: Sequence[str]) -> bool:
    if args[:1] == ["api"]:
        method = next((args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-X", "--method")), "")
        if method:
            return method.upper() != "GET"
        return "graphql" not in args and any(a.startswith(_GH_FIELD_FLAGS) for a in args)
    return args[:1] != ["search"] and not _GH_LOOKUPS.intersection(args[:2])


def _curl_acts(args: Sequence[str]) -> bool:
    if "-G" in args or "--get" in args:
        return False
    method = next((args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-X", "--request")), "GET")
    return method.upper() not in ("GET", "HEAD") or any(a.startswith(_CURL_SEND_FLAGS) for a in args)


def _segment_acts(segment: str) -> bool:
    words = _command_words(segment)
    if not words or words[0] in _NO_COMMAND or words[0].startswith(("#", ">", "<", "2>")):
        return False
    head, args = words[0].rsplit("/", 1)[-1], words[1:]
    if head == "-v" or _ABOUT_ITSELF.intersection(args[:2]):
        return False
    if head == "git":
        return _git_acts(args)
    if head == "gh":
        return _gh_acts(args)
    if head == "curl":
        return _curl_acts(args)
    if head.startswith("python"):
        script = next((a for a in args if a in ("-", "-c", "-m") or not a.startswith("-")), "-")
        return script not in ("-", "-c") and not script.startswith("<")
    if head in _LOOKUP_SUBCOMMANDS:
        return not _LOOKUP_SUBCOMMANDS[head].intersection(args[:1])
    return head not in _LOOKUP_HEADS


def _command_acts(command: str) -> bool:
    # Splitting on operators alone would read the quoted text around $( ) as commands.
    outer, inner = hookkit.split_substitutions(command)
    return any(map(_segment_acts, hookkit.split_segments(outer))) or any(map(_command_acts, inner))


def is_action(name: str, given: Mapping[str, Any]) -> bool:
    if name in ("Agent", "Task") or is_write_call(name, given):
        return True
    if name == "Bash":
        return _command_acts(hookkit.strip_heredocs(str(given.get("command") or "")))
    return name.startswith("mcp__") and bool(_MCP_ACTIONS.intersection(name.rsplit("__", 1)[-1].split("_")))


def _tool_calls(lines: Sequence[Line]) -> Iterator[_ToolCall]:
    for at, row in lines:
        message = row.get("message")
        content = message.get("content") if isinstance(message, Mapping) else None
        if row.get("type") != "assistant" or row.get("isSidechain") or not isinstance(content, list):
            continue
        response = str(message.get("id") or at) if isinstance(message, Mapping) else str(at)
        for block in content:
            if isinstance(block, Mapping) and block.get("type") == "tool_use":
                given = block.get("input")
                yield _ToolCall(at, response, str(block.get("name") or ""),
                                given if isinstance(given, Mapping) else {}, row.get("cwd"))


def _last_result(lines: Sequence[Line], default: float) -> float:
    ends = [
        at for at, row in lines
        if row.get("type") == "user" and not row.get("isSidechain")
        and isinstance(content := hookkit.message_content(row), list)
        and any(isinstance(block, Mapping) and block.get("type") == "tool_result" for block in content)
    ]
    return max([default, *ends])


def _listed(call: _ToolCall) -> list[str]:
    """The directories a call lists, absolute."""
    if call.name == "Glob":
        if not str(call.given.get("pattern") or "").rsplit("/", 1)[-1].startswith("*"):
            return []
        return [path for path in [hookkit.resolve(str(call.given.get("path") or "."), call.cwd)] if path]
    if call.name != "Bash":
        return []
    found: list[str] = []
    for segment in hookkit.command_segments(hookkit.strip_heredocs(str(call.given.get("command") or "")), call.cwd):
        words = _command_words(segment.text)
        if not words or words[0].rsplit("/", 1)[-1] not in _LISTERS or _NAMED_SEARCH.search(segment.text):
            continue
        operands = [w for w in words[1:] if w.startswith(("/", "~", ".", "$HOME"))] or ["."]
        found += [
            path for path in (hookkit.resolve(operand, segment.cwd) for operand in operands)
            if path and not os.path.splitext(path)[1]
        ]
    return found


def _named_paths(request: str) -> list[str]:
    return [path for path in (hookkit.resolve(p, None) for p in _NAMED_PATH.findall(request)) if path]


def _near(listed: str, named: str) -> bool:
    return listed == os.path.dirname(named) or f"{listed}/".startswith(f"{named}/")


def _reads_the_past(call: _ToolCall) -> bool:
    keys = ("command",) if call.name == "Bash" else ("file_path", "path", "pattern")
    return any(_PAST_RECORDS.search(str(call.given.get(key) or "")) for key in keys)


def _is_unrelated(call: _ToolCall, request: str, named: Sequence[str]) -> bool:
    if _reads_the_past(call) and not _ASKS_ABOUT_PAST.search(request):
        return True
    return bool(named) and any(not any(_near(path, name) for name in named) for path in _listed(call))


def _repeats(calls: Sequence[_ToolCall]) -> int:
    seen = {
        (call.name, json.dumps({k: v for k, v in call.given.items() if k not in ("description", "timeout")},
                               sort_keys=True, default=str))
        for call in calls
    }
    return len(calls) - len(seen)


def measure_prep(lines: Sequence[Line], began: float, request: str = "") -> Prep | None:
    """The preparation of one turn, from its transcript lines. None when it called no tool."""
    ordered = sorted(lines, key=lambda item: item[0])
    calls = list(_tool_calls(ordered))
    if not calls:
        return None
    action = next((i for i, call in enumerate(calls) if is_action(call.name, call.given)), None)
    if action is None:
        before, end = calls, _last_result(ordered, calls[-1].at)
    else:
        before = [call for call in calls[:action] if call.response != calls[action].response]
        end = calls[action].at
    named = _named_paths(request)
    return Prep(
        calls=len(before),
        round_trips=len({call.response for call in before}),
        sec=max(0.0, end - began),
        repeated=_repeats(before),
        unrelated=sum(_is_unrelated(call, request, named) for call in before),
        acted=action is not None,
    )


def format_prep(prep: Prep) -> str:
    lead = "준비" if prep.acted else "조회 턴,"
    return (f"{lead} 도구 {prep.calls}회·왕복 {prep.round_trips}회·{prep.sec:.0f}초, "
            f"중복 열람 {prep.repeated}회, 무관 탐색 {prep.unrelated}회")
