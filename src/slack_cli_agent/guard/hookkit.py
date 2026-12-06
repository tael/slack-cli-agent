"""Pieces every tool-call hook shares: the deny reply, splitting a shell line
into the commands it runs, and reading the session transcript.

Stdlib only. The hook scripts import it as
``slack_cli_agent.guard.hookkit`` and fall back to putting the src root on
sys.path when run straight from a checkout.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def deny(reason: str) -> None:
    """Print the PreToolUse reply that refuses this call with ``reason``."""
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }, ensure_ascii=False))


def append_jsonl(path: Path | None, record: Mapping[str, object]) -> None:
    """Append one JSON line to an opt-in hook log. A missing path or a write
    error is ignored: logging must never fail the tool call."""
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        return


_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HEREDOC_OP = re.compile(r"<<(-?)[ \t]*\\?(['\"]?)([A-Za-z0-9_.\-]+)\2")
_TWO_CHAR_OPS = ("&&", "||", ";;")
_ONE_CHAR_OPS = frozenset(";|&")
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})

#: Given the words before ``<<``, whether the heredoc body is shell the
#: command goes on to run.
BodyRule = Callable[[Sequence[str]], bool]


def shell_runs_body(head: Sequence[str]) -> bool:
    """``bash <<EOF`` runs its body; ``cat > f <<EOF`` or ``python - <<EOF``
    does not run it as shell."""
    body = [w for w in head if not _ASSIGNMENT.match(w)]
    return bool(body) and os.path.basename(body[0]) in SHELLS


def _scan(
    command: str, runs_body: BodyRule = shell_runs_body,
) -> tuple[list[tuple[int, int, int]], list[tuple[int, int]]]:
    """(command spans with their subshell depth, heredoc body spans) of a
    shell line.

    Command spans are cut at shell operators that sit outside quotes:
    ``; & | && || ;;``, newlines, parentheses and command substitution
    (``$(`` and backticks, which also open a new command inside double
    quotes). A ``#`` comment belongs to no command, and neither does a
    heredoc body unless ``runs_body`` says the command runs it.
    """
    spans: list[tuple[int, int, int]] = []
    bodies: list[tuple[int, int]] = []
    start = 0
    i = 0
    n = len(command)
    quote = ""
    delimiters: list[str] = []
    # One entry per open "(", "$(" or backtick: its kind and the quote state
    # to return to when it closes. "$(" inside double quotes starts unquoted.
    nesting: list[tuple[str, str]] = []

    def cut(end: int, resume: int) -> None:
        nonlocal start
        if command[start:end].strip():
            spans.append((start, end, len(nesting)))
        start = resume

    while i < n:
        c = command[i]
        if quote == "'":
            if c == "'":
                quote = ""
            i += 1
            continue
        if c == "\\":
            i += 2
            continue
        if c == "`" and nesting and nesting[-1][0] == "`" and not quote:
            cut(i, i + 1)
            quote = nesting.pop()[1]
            i += 1
            continue
        if command.startswith("$(", i) or c == "`":
            width = 2 if c == "$" else 1
            cut(i, i + width)
            nesting.append(("$(" if width == 2 else "`", quote))
            quote = ""
            i += width
            continue
        if quote == '"':
            if c == '"':
                quote = ""
            i += 1
            continue
        if c in "'\"":
            quote = c
            i += 1
            continue
        if c == "(":
            cut(i, i + 1)
            nesting.append(("(", ""))
            i += 1
            continue
        if c == ")":
            cut(i, i + 1)
            if nesting and nesting[-1][0] != "`":
                quote = nesting.pop()[1]
            i += 1
            continue
        if c == "#" and (i == 0 or command[i - 1] in " \t\n;&|()"):
            newline = command.find("\n", i)
            cut(i, i)
            i = n if newline < 0 else newline
            start = i
            continue
        if command.startswith("<<", i) and not command.startswith("<<<", i):
            match = _HEREDOC_OP.match(command, i)
            if match:
                if not runs_body(words(command[start:i])):
                    delimiters.append(match.group(3))
                i = match.end()
                continue
        if c == "&" and ((i and command[i - 1] in "<>") or command.startswith(">", i + 1)):
            i += 1
            continue
        if c == "\n":
            cut(i, i + 1)
            i += 1
            for delimiter in delimiters:
                body_start = i
                while i < n:
                    newline = command.find("\n", i)
                    line_end = n if newline < 0 else newline
                    line = command[i:line_end]
                    i = n if newline < 0 else newline + 1
                    if line.strip() == delimiter:
                        break
                bodies.append((body_start, i))
            delimiters = []
            start = i
            continue
        if command.startswith(_TWO_CHAR_OPS, i):
            cut(i, i + 2)
            i += 2
            continue
        if c in _ONE_CHAR_OPS:
            cut(i, i + 1)
            i += 1
            continue
        i += 1
    cut(n, n)
    return spans, bodies


def split_segments(command: str) -> list[str]:
    """The simple commands of a shell line, each a substring of ``command``.

    Text inside quotes, heredoc bodies and comments is never split into a
    command of its own: ``cat > f <<EOF`` followed by ``grep -r x .`` in the
    body writes that text to a file, it does not run it.
    """
    spans, _ = _scan(command)
    return [command[a:b] for a, b, _depth in spans]


def strip_heredocs(command: str, runs_body: BodyRule = shell_runs_body) -> str:
    """``command`` without the heredoc bodies it does not run."""
    _, bodies = _scan(command, runs_body)
    kept: list[str] = []
    position = 0
    for a, b in bodies:
        kept.append(command[position:a])
        position = b
    kept.append(command[position:])
    return "".join(kept)


def words(segment: str) -> list[str]:
    """Shell words of one command; plain whitespace split when quotes do not
    balance."""
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


@dataclass(frozen=True)
class Segment:
    text: str
    words: tuple[str, ...]
    #: Directory the command runs in after earlier ``cd``s on the same line;
    #: None once a ``cd`` target could not be worked out.
    cwd: str | None


def _home() -> str:
    return os.environ.get("HOME") or os.path.expanduser("~")


def resolve(path: str, cwd: str | None) -> str | None:
    """Absolute form of a path argument, or None when it depends on an
    unknown directory or on a shell expansion other than the home."""
    path = path.replace("${HOME}", "~").replace("$HOME", "~")
    if path == "~" or path.startswith("~/"):
        path = _home() + path[1:]
    if "$" in path or "`" in path or path.startswith("~"):
        return None
    if os.path.isabs(path):
        return os.path.normpath(path)
    if cwd is None:
        return None
    return os.path.normpath(os.path.join(cwd, path))


def _cd_target(args: Sequence[str], here: str | None) -> str | None:
    operands = [a for a in args if not (a.startswith("-") and a != "-")]
    if not operands:
        return _home()
    if operands[0] == "-":
        return None
    return resolve(operands[0], here)


def command_segments(command: str, cwd: str | None) -> list[Segment]:
    """Each simple command of ``command`` with the directory it runs in.

    A ``cd`` or ``pushd`` moves the directory for the commands after it, so
    in ``cd /other && grep -r x .`` the dot is ``/other``, not ``cwd``.
    """
    spans, _ = _scan(command)
    # A cd inside ( ... ) or $( ... ) only moves that subshell.
    at_depth: list[str | None] = [cwd]
    segments: list[Segment] = []
    for a, b, depth in spans:
        del at_depth[depth + 1:]
        while len(at_depth) <= depth:
            at_depth.append(at_depth[-1])
        text = command[a:b]
        tokens = words(text)
        segments.append(Segment(text, tuple(tokens), at_depth[depth]))
        body = [t for t in tokens if not _ASSIGNMENT.match(t)]
        if body and body[0] in ("cd", "pushd"):
            at_depth[depth] = _cd_target(body[1:], at_depth[depth])
    return segments


#: Claude Code records a Stop hook's block as a user row starting with this,
#: which is the same request going on, not a new one.
STOP_HOOK_FEEDBACK_PREFIX = "Stop hook feedback"

TAIL_BYTES = 600_000


def read_records(path: Path | str, tail_bytes: int | None = TAIL_BYTES) -> list[dict[str, Any]]:
    """JSON object lines of a transcript, the last ``tail_bytes`` only when
    set. Unreadable files and malformed lines are skipped."""
    try:
        with open(path, "rb") as handle:
            if tail_bytes is not None:
                size = os.fstat(handle.fileno()).st_size
                if size > tail_bytes:
                    handle.seek(size - tail_bytes)
                    handle.readline()
            raw = handle.read()
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", "ignore").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def message_content(row: Mapping[str, object]) -> object:
    message = row.get("message")
    return message.get("content") if isinstance(message, Mapping) else None


def is_human_input(row: Mapping[str, object]) -> bool:
    """A user row a person sent: not tool results, not Stop hook feedback."""
    if row.get("type") != "user":
        return False
    content = message_content(row)
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        if any(isinstance(b, Mapping) and b.get("type") == "tool_result" for b in content):
            return False
        text = next(
            (str(b.get("text") or "") for b in content if isinstance(b, Mapping) and b.get("type") == "text"),
            "",
        )
    else:
        return False
    return not text.lstrip().startswith(STOP_HOOK_FEEDBACK_PREFIX)


def rows_since_human_input(rows: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
    """Rows from (and including) the last human input onward; all rows when
    there is none."""
    start = 0
    for index, row in enumerate(rows):
        if is_human_input(row):
            start = index
    return list(rows[start:])


def result_text(block: Mapping[str, object]) -> str:
    """The text of a tool_result block."""
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(b.get("text", "")) for b in content if isinstance(b, Mapping))
    return ""


#: Claude Code writes a PreToolUse deny into the transcript as
#: "PreToolUse:<Tool> hook error: <reason>", so the reason does not start the
#: tool_result.
_HOOK_ERROR_PREFIX = re.compile(r"^PreToolUse:\S+ hook error:\s*")


def is_denial(result: str, marker: str) -> bool:
    """A tool_result a guard whose reasons start with ``marker`` produced."""
    return _HOOK_ERROR_PREFIX.sub("", result.lstrip(), count=1).startswith(marker)


@dataclass
class Use:
    tool_use_id: str
    name: str
    tool_input: dict[str, Any]
    denied: bool = False
    #: The call's tool_result text and error flag once it is on record.
    result: str | None = None
    is_error: bool = False


@dataclass
class Response:
    message_id: Any
    uses: list[Use] = field(default_factory=list)


def responses_since_prompt(records: Sequence[Mapping[str, Any]], marker: str | None = None) -> list[Response]:
    """This request's tool-calling responses, one per assistant message id.

    With ``marker``, a use whose tool_result is that guard's denial is marked
    ``denied``.
    """
    responses: list[Response] = []
    by_id: dict[str, Use] = {}
    for record in records:
        if not isinstance(record, Mapping):
            continue
        kind = record.get("type")
        content = message_content(record)
        if kind == "user":
            if is_human_input(record):
                responses = []
                by_id = {}
                continue
            for block in content if isinstance(content, list) else []:
                if not (isinstance(block, Mapping) and block.get("type") == "tool_result"):
                    continue
                use = by_id.get(str(block.get("tool_use_id")))
                if use is None:
                    continue
                use.result = result_text(block)
                use.is_error = bool(block.get("is_error"))
                if marker and is_denial(use.result, marker):
                    use.denied = True
            continue
        if kind != "assistant" or not isinstance(content, list):
            continue
        uses = [
            Use(str(b.get("id", "")), str(b.get("name", "")), b.get("input") or {})
            for b in content
            if isinstance(b, Mapping) and b.get("type") == "tool_use"
        ]
        if not uses:
            continue
        message = record.get("message")
        message_id = message.get("id") if isinstance(message, Mapping) else None
        if responses and responses[-1].message_id == message_id:
            responses[-1].uses.extend(uses)
        else:
            responses.append(Response(message_id, uses))
        for use in uses:
            by_id[use.tool_use_id] = use
    return responses
