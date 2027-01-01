"""Pieces every tool-call hook shares: the PreToolUse guard runner and its
reply, splitting a shell line into the commands it runs, and reading the
session transcript.

Stdlib only. The hook scripts import it as
``slack_cli_agent.guard.hookkit`` and fall back to putting the src root on
sys.path when run straight from a checkout.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shlex
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from slack_cli_agent.core.jsonl import jsonl_lines
from slack_cli_agent.core.markers import REWRITE_PROMPT_LEADS
from slack_cli_agent.guard import repeat_deny


@dataclass(frozen=True)
class GuardResult:
    """What one PreToolUse guard decided. A non-empty ``deny`` refuses the
    call. ``context`` goes to the model as additionalContext. ``updated_input``
    replaces the tool input, and the ``context`` beside it explains that
    rewrite."""

    deny: str = ""
    context: str = ""
    updated_input: dict[str, Any] | None = None
    #: Which rule of the guard fired, and the text or counters that fired it.
    #: Only the guard log reads them. Every deny sets ``rule_id``: the daily
    #: summary counts by it, so it stays the same when the wording changes.
    rule_id: str = ""
    match: str = ""


class Call:
    """One PreToolUse call as the guards of one hook process see it."""

    def __init__(self, data: dict[str, Any], env: Mapping[str, str] | None = None) -> None:
        self.data = data
        self.env: Mapping[str, str] = env if env is not None else os.environ
        #: Values guards of the same process hand on to later guards.
        self.shared: dict[str, Any] = {}
        self._records: list[dict[str, Any]] | None = None

    @property
    def tool_name(self) -> str:
        return str(self.data.get("tool_name") or "")

    @property
    def tool_input(self) -> dict[str, Any]:
        raw = self.data.get("tool_input")
        return raw if isinstance(raw, dict) else {}

    def records(self, fresh: bool = False) -> list[dict[str, Any]]:
        """The transcript's records back to the current request at least, read
        once and shared by later guards. ``fresh`` reads again, and later
        guards get that newer read. Callers must not modify the list."""
        path = self.data.get("transcript_path")
        if not path:
            return []
        if fresh or self._records is None:
            self._records = read_request_records(str(path))
        return self._records


Check = Callable[[Call], "GuardResult | None"]


@dataclass(frozen=True)
class Guard:
    name: str
    check: Check
    #: Only judged for Bash calls.
    bash_only: bool = False


#: Appended to every deny reason. Reasons keep their own start because the
#: guards recognise their earlier denials by it.
GUARD_TAG = "\n[가드: {name}]"

#: The one log every PreToolUse guard writes to, under SCA_STATE_DIR.
GUARD_LOG_FILE = "pretool-guards.jsonl"
STATE_DIR_ENV = "SCA_STATE_DIR"
LOG_REASON_CHARS = 4000


def guard_log_path(env: Mapping[str, str]) -> Path | None:
    state_dir = env.get(STATE_DIR_ENV)
    return Path(state_dir) / GUARD_LOG_FILE if state_dir else None


#: Stdlib-only on purpose: hooks run synchronously and must not import the
#: engine's secret scrubber.
_SECRET_PATTERNS = (
    re.compile(r"xox[a-zA-Z]-[A-Za-z0-9-]{6,}"),
    re.compile(r"xapp-[A-Za-z0-9-]{6,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{8,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{8,}"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{12,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(r"(?i)((?:password|passwd|token|secret|api[_-]?key)\w*[\"']?\s*[=:]\s*[\"']?)[^\s\"'&,;]+"),
)
INPUT_SUMMARY_CHARS = 300
LOG_MATCH_CHARS = 200


def mask_secrets(text: str) -> str:
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(lambda m: (m.group(1) if m.groups() else "") + "***", text)
    return text


def summarize_input(tool_input: Mapping[str, Any]) -> str:
    """The tool input as ``key=value`` pairs, masked, cut to a short line."""
    parts = []
    for key, value in tool_input.items():
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        parts.append(f"{key}={text}")
    line = " ".join(" ".join(parts).split())
    return mask_secrets(line)[:INPUT_SUMMARY_CHARS]


def input_sha(tool_input: Mapping[str, Any]) -> str:
    raw = json.dumps(tool_input, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:12]


def _log(call: Call, guard: str, decision: str, reason: str, result: GuardResult | None = None) -> None:
    record: dict[str, Any] = {
        "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "session": call.data.get("session_id"),
        "guard": guard,
        "tool": call.tool_name,
        "decision": decision,
        "reason": mask_secrets(reason)[:LOG_REASON_CHARS],
    }
    turn = call.env.get(repeat_deny.TURN_ENV, "").strip()
    if turn:
        record["turn"] = turn
    agent = repeat_deny.agent_of(call.data)
    if agent:
        record["agent"] = agent
    if decision in ("deny", "rewrite"):
        extra: dict[str, str] = {}
        if call.tool_input:
            extra["input_summary"] = summarize_input(call.tool_input)
            extra["input_sha"] = input_sha(call.tool_input)
        if result is not None:
            extra["rule_id"] = result.rule_id
            extra["match"] = mask_secrets(result.match)[:LOG_MATCH_CHARS]
        record.update({k: v for k, v in extra.items() if v})
    append_jsonl(guard_log_path(call.env), record)


def _repeat_notice(call: Call, guard: str, reason: str) -> str:
    prior = repeat_deny.prior_denials(
        guard_log_path(call.env), call.data.get("session_id"), guard,
        repeat_deny.turn_of(call.env), repeat_deny.agent_of(call.data),
    )
    return repeat_deny.with_repeat_notice(reason, prior)


def _changed(new: Mapping[str, Any], old: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in new.items() if value != old.get(key)}


def _judge(guard: Guard, call: Call) -> GuardResult | None:
    try:
        return guard.check(call)
    except Exception as exc:  # noqa: BLE001 - a broken guard must not block the tool
        _log(call, guard.name, "error", f"{type(exc).__name__}: {exc}")
        return None


def _layered(
    guard: Guard, call: Call, result: GuardResult, updated: dict[str, Any] | None,
) -> tuple[GuardResult, dict[str, Any]] | None:
    """``result`` and the input with its rewrite laid over ``updated``, the one
    earlier guards made. A field both changed is rewritten again from the
    earlier value; None when the guard then has nothing to rewrite."""
    assert result.updated_input is not None
    if updated is None:
        return result, dict(result.updated_input)
    # Later guards judge the input as the model wrote it, so only the fields
    # a later rewrite changed are laid over the earlier ones.
    changed = _changed(result.updated_input, call.tool_input)
    if any(updated.get(key) != call.tool_input.get(key) for key in changed):
        rewritten = copy.copy(call)
        rewritten.data = {**call.data, "tool_input": updated}
        again = _judge(guard, rewritten)
        if again is None or again.updated_input is None:
            return None
        result, changed = again, _changed(again.updated_input, updated)
    return result, {**updated, **changed}


def run_guards(guards: Sequence[Guard], call: Call) -> dict[str, Any] | None:
    """Run ``guards`` in order and return the PreToolUse reply, or None.

    The first deny wins and later guards do not run. Context injected by an
    earlier guard rides on that deny: a guard may inject once
    per request, so dropping it would lose it for the whole request. A
    rewrite's input and its context are dropped on a deny. A rewrite of a
    field an earlier guard changed is made again from the changed input, so
    both stay; its verdict is still the one on the original input. A guard that
    raises is logged and skipped, so its error never blocks the tool.
    """
    contexts: list[str] = []
    updated: dict[str, Any] | None = None
    rewrite_contexts: list[str] = []
    for guard in guards:
        if guard.bash_only and call.tool_name != "Bash":
            continue
        result = _judge(guard, call)
        if result is None:
            continue
        if result.deny:
            reason = _repeat_notice(call, guard.name, result.deny)
            _log(call, guard.name, "deny", result.deny, result)
            out: dict[str, Any] = {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason + GUARD_TAG.format(name=guard.name),
            }
            if contexts:
                out["additionalContext"] = "\n\n".join(contexts)
            return {"hookSpecificOutput": out}
        if result.updated_input is not None:
            layered = _layered(guard, call, result, updated)
            if layered is not None:
                result, updated = layered
                if result.context:
                    rewrite_contexts.append(result.context)
                _log(call, guard.name, "rewrite", result.context, result)
            continue
        if result.context:
            contexts.append(result.context)
            _log(call, guard.name, "context", result.context)
    contexts = rewrite_contexts + contexts
    if updated is None and not contexts:
        return None
    out = {"hookEventName": "PreToolUse"}
    if updated is not None:
        out["updatedInput"] = updated
    if contexts:
        out["additionalContext"] = "\n\n".join(contexts)
    return {"hookSpecificOutput": out}


def serve(guards: Sequence[Guard]) -> int:
    """Read one hook payload from stdin, run ``guards`` and print the reply.
    Always exit 0: a denial travels in the JSON, never as a failed hook."""
    try:
        data = json.load(sys.stdin)
    except Exception:  # noqa: BLE001 - an unreadable payload lets the tool run
        return 0
    if not isinstance(data, dict):
        return 0
    reply = run_guards(guards, Call(data))
    if reply is not None:
        print(json.dumps(reply, ensure_ascii=False))
    return 0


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


class _Substitutions:
    """Records the outermost command substitutions while ``_scan`` walks a line."""

    def __init__(self) -> None:
        self.spans: list[tuple[int, int, int, int]] = []
        self._opened: list[tuple[int, int]] = []

    def open(self, nesting: list[tuple[str, str]], at: int, width: int, quote: str) -> None:
        self._opened.append((at, width))
        nesting.append(("$(" if width == 2 else "`", quote))

    def close(self, nesting: list[tuple[str, str]], at: int) -> str:
        """Pop one nesting level and return the quote state outside it."""
        kind, outer_quote = nesting.pop()
        if kind != "(":
            start, width = self._opened.pop()
            if not self._opened:
                self.spans.append((start, start + width, at, at + 1))
        return outer_quote


def _scan(
    command: str, runs_body: BodyRule = shell_runs_body,
) -> tuple[list[tuple[int, int, int]], list[tuple[int, int]], list[tuple[int, int, int, int]]]:
    """(command spans with their subshell depth, heredoc body spans,
    outermost command substitutions) of a shell line. A substitution is
    (start, body start, body end, end); an unclosed one is left out.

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
    substitutions = _Substitutions()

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
            quote = substitutions.close(nesting, i)
            i += 1
            continue
        if command.startswith("$(", i) or c == "`":
            width = 2 if c == "$" else 1
            cut(i, i + width)
            substitutions.open(nesting, i, width, quote)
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
                quote = substitutions.close(nesting, i)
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
    return spans, bodies, substitutions.spans


def split_segments(command: str) -> list[str]:
    """The simple commands of a shell line, each a substring of ``command``.

    Text inside quotes, heredoc bodies and comments is never split into a
    command of its own: ``cat > f <<EOF`` followed by ``grep -r x .`` in the
    body writes that text to a file, it does not run it.
    """
    spans, _, _ = _scan(command)
    return [command[a:b] for a, b, _depth in spans]


def strip_heredocs(command: str, runs_body: BodyRule = shell_runs_body) -> str:
    """``command`` without the heredoc bodies it does not run."""
    _, bodies, _ = _scan(command, runs_body)
    kept: list[str] = []
    position = 0
    for a, b in bodies:
        kept.append(command[position:a])
        position = b
    kept.append(command[position:])
    return "".join(kept)


def map_heredocs(command: str, transform: Callable[[Sequence[str], str], str]) -> str:
    """``command`` with each heredoc body replaced by ``transform(head, body)``,
    where ``head`` is the words before its ``<<``."""
    heads: list[Sequence[str]] = []

    def record(head: Sequence[str]) -> bool:
        heads.append(head)
        return False

    _, bodies, _ = _scan(command, record)
    mapped: list[str] = []
    position = 0
    for head, (a, b) in zip(heads, bodies, strict=False):
        mapped.append(command[position:a])
        mapped.append(transform(head, command[a:b]))
        position = b
    mapped.append(command[position:])
    return "".join(mapped)


def split_substitutions(command: str) -> tuple[str, list[str]]:
    """``command`` with each command substitution replaced by ``_``, and the
    substituted commands. Splitting the first keeps the words after a
    substitution on the command they belong to."""
    _, _, substitutions = _scan(command)
    outer: list[str] = []
    position = 0
    for start, _, _, end in substitutions:
        outer.append(command[position:start])
        position = end
    outer.append(command[position:])
    return "_".join(outer), [command[a:b] for _, a, b, _ in substitutions]


_INNER_SHELL = re.compile(
    r"\b(?:(?:sh|bash|zsh|dash)\s+(?:-\w+\s+)*?-\w*c|eval)\s+(['\"])(.*?)\1", re.DOTALL
)


def inner_shell_cmds(command: str) -> list[str]:
    """Quoted command strings that ``sh -c`` or ``eval`` goes on to run."""
    return [m.group(2) for m in _INNER_SHELL.finditer(command)]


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
    spans, _, _ = _scan(command)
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
TAIL_GROWTH = 4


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
    for line in jsonl_lines(raw.decode("utf-8", "ignore")):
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


TEAMMATE_MESSAGE_PREFIX = "Another Claude session sent a message:"

_TEAMMATE_ID = re.compile(r'<teammate-message\s[^>]*?teammate_id="([^"]+)"')


def _first_text(row: Mapping[str, object]) -> str | None:
    """A user row's text: the string content, or the first text block;
    None for tool results and other shapes."""
    content = message_content(row)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(b, Mapping) and b.get("type") == "tool_result" for b in content):
            return None
        return next(
            (str(b.get("text") or "") for b in content if isinstance(b, Mapping) and b.get("type") == "text"),
            "",
        )
    return None


AGENT_TEAMS_ENV = "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"


def agent_teams_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """True when the hook runs in an interactive agent-team turn. Only that
    path sets the flag on the claude process; hooks inherit it. Off it, a
    user message starting with the teammate sentence is plain human input."""
    env = os.environ if environ is None else environ
    return env.get(AGENT_TEAMS_ENV) == "1"


def is_teammate_message(
    row: Mapping[str, object], environ: Mapping[str, str] | None = None,
) -> bool:
    """A user row Claude Code writes when a teammate sends the lead a message.
    It is not a new request. Never true outside an agent-team turn."""
    if not agent_teams_enabled(environ):
        return False
    if row.get("type") != "user":
        return False
    text = _first_text(row)
    return text is not None and text.lstrip().startswith(TEAMMATE_MESSAGE_PREFIX)


def _teammate_message_body(row: Mapping[str, object]) -> str:
    return _first_text(row) or ""


def spawned_teammates(rows: Sequence[Mapping[str, object]]) -> list[str]:
    """Names of the teammates the lead spawned in these rows, in order."""
    names: list[str] = []
    for row in rows:
        result = row.get("toolUseResult")
        if isinstance(result, Mapping) and result.get("status") == "teammate_spawned" and result.get("name"):
            name = str(result["name"])
            if name not in names:
                names.append(name)
    return names


def idle_teammates(rows: Sequence[Mapping[str, object]]) -> set[str]:
    """Names of the teammates that told the lead they went idle."""
    idle: set[str] = set()
    for row in rows:
        if not is_teammate_message(row):
            continue
        body = _teammate_message_body(row)
        found = _TEAMMATE_ID.search(body)
        if found and '"type":"idle_notification"' in body.replace(" ", ""):
            idle.add(found.group(1))
    return idle


def teammates_pending(
    rows: Sequence[Mapping[str, object]], background_tasks: object = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """True while this request's teammates have not all reported idle, so a
    Stop now is an intermediate one. ``rows`` are the request's rows. Without
    a spawn record, running teammate background tasks count only until the
    first teammate message arrives (the final Stop still lists them). Always
    False outside an agent-team turn."""
    if not agent_teams_enabled(environ):
        return False
    spawned = spawned_teammates(rows)
    if spawned:
        return bool(set(spawned) - idle_teammates(rows))
    running = isinstance(background_tasks, list) and any(
        isinstance(t, Mapping) and t.get("type") == "teammate" and t.get("status") == "running"
        for t in background_tasks
    )
    return running and not any(is_teammate_message(r, environ) for r in rows)


def is_human_input(row: Mapping[str, object]) -> bool:
    """A user row a person sent: not tool results, not Stop hook feedback,
    not a teammate's message."""
    if row.get("type") != "user":
        return False
    if is_teammate_message(row):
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


def is_rewrite_prompt(row: Mapping[str, object]) -> bool:
    """A human-input row that is the bot's own prompt to rewrite a reply of the
    same request (late addendum, watch action), not a new request."""
    if not is_human_input(row):
        return False
    content = message_content(row)
    if isinstance(content, list):
        content = next(
            (b.get("text") for b in content if isinstance(b, Mapping) and b.get("type") == "text"), ""
        )
    return isinstance(content, str) and content.lstrip().startswith(REWRITE_PROMPT_LEADS)


def read_request_records(path: Path | str) -> list[dict[str, Any]]:
    """The transcript's tail, widened until it holds the row that started the
    current request. Without that row a guard cannot tell when the request
    began, and its caps never trip."""
    try:
        size = os.stat(path).st_size
    except OSError:
        return []
    tail = TAIL_BYTES
    records = read_records(path, tail)
    while tail < size and not any(_starts_request(r) for r in records):
        tail *= TAIL_GROWTH
        records = read_records(path, tail)
    return records


def _starts_request(row: Mapping[str, object]) -> bool:
    return is_human_input(row) and not row.get("isMeta") and not is_rewrite_prompt(row)


def request_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drops the user lines Claude Code writes for hook feedback (isMeta,
    such as "Stop hook feedback:"). They are not a new request, and taking
    them for one would forget the Agent calls the main already made."""
    return [
        r for r in records
        if not (r.get("type") == "user" and (r.get("isMeta") or is_teammate_message(r)))
    ]


def rows_since_request(rows: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
    """Rows from the last new request onward. Rewrite prompts of the same
    request do not start a new one, so tool results before them stay."""
    start = 0
    for index, row in enumerate(rows):
        if is_human_input(row) and not is_rewrite_prompt(row):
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
#: "PreToolUse:<Tool> hook error: <reason>", or "Permission denied for <Tool>:
#: <reason>" for a call a script tool made, so the reason does not start the
#: tool_result.
_HOOK_ERROR_PREFIX = re.compile(r"^(?:PreToolUse:\S+ hook error:|Permission denied for \S+:)\s*")


#: The one-line notice repeat_deny puts before a repeated denial's reason.
_REPEAT_NOTICE = re.compile(r"^\[같은 가드가[^\]\n]*\]\n")


def is_denial(result: str, marker: str) -> bool:
    """A tool_result a guard whose reasons start with ``marker`` produced."""
    text = _HOOK_ERROR_PREFIX.sub("", result.lstrip(), count=1)
    return _REPEAT_NOTICE.sub("", text, count=1).startswith(marker)


def is_hook_denied(result: str) -> bool:
    """A tool_result that any PreToolUse guard produced by denying the call."""
    return bool(_HOOK_ERROR_PREFIX.match(result.lstrip()))


@dataclass
class Use:
    tool_use_id: str
    name: str
    tool_input: dict[str, Any]
    denied: bool = False
    #: The call's tool_result text and error flag once it is on record.
    result: str | None = None
    is_error: bool = False
    #: The id of the script tool call (REPL) whose code made this call.
    ran_by: str | None = None


@dataclass
class Response:
    message_id: Any
    uses: list[Use] = field(default_factory=list)


#: Claude Code writes a script's calls as these rows while the script runs, and
#: as assistant rows, each with a message id of its own, once it has ended.
_SCRIPT_CALL_ROW = "host-row"


def _recorded_uses(record: Mapping[str, Any]) -> list[Use]:
    """The tool calls one transcript row holds."""
    if record.get("type") == _SCRIPT_CALL_ROW:
        blocks: object = [record.get("block")]
    elif record.get("type") == "assistant":
        blocks = message_content(record)
    else:
        return []
    ran_by = record.get("ranByToolUseId")
    return [
        Use(
            str(b.get("id", "")), str(b.get("name", "")), b.get("input") or {},
            ran_by=str(ran_by) if ran_by else None,
        )
        for b in (blocks if isinstance(blocks, list) else [])
        if isinstance(b, Mapping) and b.get("type") == "tool_use"
    ]


def _message_id(record: Mapping[str, Any]) -> Any:
    message = record.get("message")
    return message.get("id") if isinstance(message, Mapping) else None


def find_use(responses: Sequence[Response], tool_use_id: str | None) -> Use | None:
    if not tool_use_id:
        return None
    return next((u for r in responses for u in r.uses if u.tool_use_id == tool_use_id), None)


def _result_blocks(record: Mapping[str, Any]) -> object:
    """A user row's blocks. Claude Code blanks the result of a call a script
    made in the message and keeps its text in ``hostContent``."""
    return record.get("hostContent") or message_content(record)


def _mark_results(content: object, by_id: Mapping[str, Use], marker: str | None) -> None:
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


def responses_since_prompt(records: Sequence[Mapping[str, Any]], marker: str | None = None) -> list[Response]:
    """This request's tool-calling responses, one per assistant message id.

    Calls a script made belong to the response that ran the script: the model
    spent one round trip on all of them.

    With ``marker``, a use whose tool_result is that guard's denial is marked
    ``denied``.
    """
    rows = [r for r in records if isinstance(r, Mapping)]
    # A script's first calls can be on record before the row of the script call.
    script_message = {
        use.tool_use_id: _message_id(r) for r in rows for use in _recorded_uses(r) if use.ran_by is None
    }
    responses: list[Response] = []
    by_id: dict[str, Use] = {}
    for record in rows:
        if record.get("type") == "user":
            if is_human_input(record):
                responses = []
                by_id = {}
            else:
                _mark_results(_result_blocks(record), by_id, marker)
            continue
        uses = [use for use in _recorded_uses(record) if use.ran_by is None or use.tool_use_id not in by_id]
        if not uses:
            continue
        ran_by = uses[0].ran_by
        message_id = _message_id(record) if ran_by is None else script_message.get(ran_by, ran_by)
        by_id.update((use.tool_use_id, use) for use in uses)
        same = next((r for r in reversed(responses) if r.message_id == message_id), None)
        if same is not None and (message_id is not None or same is responses[-1]):
            same.uses.extend(uses)
        else:
            responses.append(Response(message_id, uses))
    return responses
