"""Per-engine session transcript readers, for turn-duration breakdown.

Since this
package treats the engine as swappable (see engine/base.py), the
Claude Code CLI's jsonl format is kept contained to this module. A
different engine with a different transcript format just needs a
class implementing SessionTranscriptReader; observability/slow_report.py
doesn't need to know what it is.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import re
import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from ..guard.plan_agent import is_planner_call, timing_tool_name
from .codex import CODEX_USAGE_KEY_MAP

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..config.profile import EngineSpec


@dataclass(frozen=True)
class TranscriptEvent:
    """One parsed line of session transcript, holding only what duration breakdown needs."""

    ts: float
    role: str | None
    kind: str | None  # "tool_use" | "tool_result" | "text" | "thinking" | None
    brief: str
    output_tokens: int | None
    input_tokens: int | None = None
    """Input tokens sent to the model on that turn. Used for session
    context usage (observability.slow_report.SessionContextCalculator)."""
    cache_creation_tokens: int | None = None
    cache_read_tokens: int | None = None
    request_id: str | None = None
    """Used for retry detection (observability.slow_report.detect_retries).

    A dropped-and-retried request leaves no failure event in the
    transcript — it can only be inferred from a discontinuity in cache
    usage.
    """
    thinking_stream_sec: float | None = None
    """How long the engine streamed this line's thinking block, as it timed it.

    As the engine timed it, unlike the output_tokens / assumed_tokens_per_sec
    estimate. None when the format carries none, which is what
    observability.stream_breakdown uses to decide it cannot run.
    """
    tool_input_stream_sec: float | None = None
    """How long the engine streamed this line's tool-call arguments."""
    thinking_tokens: int | None = None
    """Output tokens spent on thinking, so body tokens are output minus this."""
    sidechain: bool = False
    """True for a subagent's own line. Its wall time already sits inside the
    parent's tool call, so per-request attribution must not count it twice.
    """


@dataclass(frozen=True)
class TimingEvent:
    """One transcript line as the per-request time attribution reads it.

    Wider than TranscriptEvent on purpose: the attribution needs the lines it drops (model
    request starts, hook runs, the finish review's Stop block) and the tool call ids, so
    parallel calls and a subagent or MCP wait can be told apart. A separate type keeps the
    slow-report breakdown, which reads TranscriptEvent, unchanged.
    """

    ts: float
    kind: str
    """"api_request" | "assistant" | "tool_use" | "tool_result" | "hook" | "stop_block" | "other"."""
    tool_uses: tuple[tuple[str, str], ...] = ()
    """(call id, tool name) for every call this line opens."""
    tool_results: tuple[str, ...] = ()
    """Call ids this line closes. Empty on a tool_result means "the oldest open call"."""
    hook_sec: float = 0.0
    """How long the hooks this line reports ran, as the engine timed them."""
    message_id: str = ""
    """The model response this line belongs to (Claude: message.id). One response
    is written as several lines that share it, so a round trip is counted by
    distinct id, never by line. Empty when the reader's format has none."""


@dataclass(frozen=True)
class BlockedToolCall:
    """One blocked main-thread tool call, with the input and reason a footer
    name alone drops. resolved is True when a later call in the same turn
    produced a non-error result: the refusal redirected the turn and the
    alternative went through, so it needs no operator action."""

    tool: str
    tool_input: Mapping[str, Any]
    reason: str
    resolved: bool


@dataclass(frozen=True)
class FailedToolCall:
    """One main-thread tool call that failed for a reason other than a block."""

    tool: str
    tool_input: Mapping[str, Any]
    reason: str


@dataclass(frozen=True)
class _ToolResult:
    order: int
    tool: str
    tool_input: Mapping[str, Any]
    body: str
    is_error: bool


_EXIT_CODE_RE = re.compile(r"\s*Exit code (\d+)")


def _nonzero_exit(body: str) -> bool:
    match = _EXIT_CODE_RE.match(body)
    return bool(match) and int(match.group(1)) != 0  # type: ignore[union-attr]


def _parse_iso_ts(value: Any) -> float | None:
    """Converts an ISO8601 timestamp to epoch seconds, or None on failure.

    Shared by every reader in this module since every engine's jsonl
    transcript uses the same top-level "timestamp" field and format.
    """
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (ValueError, TypeError):
        return None


def _read_timestamped_lines(path: Path) -> list[tuple[float, dict[str, Any]]]:
    """Reads a jsonl file into (timestamp, line) pairs, skipping anything
    unreadable: a missing file, an unreadable one, a broken JSON line, a
    line that isn't an object, or one with no parseable "timestamp".

    Shared by every reader below — the tolerance for partially-broken
    lines is the same regardless of which engine wrote the file.
    """
    if not path.exists():
        return []
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return []
    lines: list[tuple[float, dict[str, Any]]] = []
    for raw_line in text.splitlines():
        try:
            data = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        ts = _parse_iso_ts(data.get("timestamp"))
        if ts is None:
            continue
        lines.append((ts, data))
    return lines


class SessionTranscriptReader(ABC):
    """Contract for reading one session's transcript as a list of events.

    Returns an empty list rather than raising when the transcript is
    missing or unreadable — a duration-breakdown failure shouldn't
    wreck handling of an already-completed request.
    """

    @abstractmethod
    def read(self, session_id: str) -> list[TranscriptEvent]: ...

    def read_timing(self, session_id: str, since_ts: float | None = None) -> list[TimingEvent]:
        """Events for per-request time attribution, oldest first.

        The default derives them from read(): no call ids, no model request
        starts and no hook times, so a tool_result closes the oldest open
        call. A reader whose format carries more overrides this.
        """
        events: list[TimingEvent] = []
        for seq, event in enumerate(self.read(session_id)):
            if since_ts is not None and event.ts < since_ts:
                continue
            if event.role == "assistant" and event.kind == "tool_use":
                name = event.brief.split(" ", 1)[0] if event.brief else "?"
                events.append(TimingEvent(ts=event.ts, kind="tool_use", tool_uses=((f"#{seq}", name),)))
            elif event.kind == "tool_result":
                events.append(TimingEvent(ts=event.ts, kind="tool_result"))
            elif event.role == "assistant":
                events.append(TimingEvent(ts=event.ts, kind="assistant"))
            else:
                events.append(TimingEvent(ts=event.ts, kind="other"))
        return events

    @property
    def splits_tool_time(self) -> bool:
        """Whether this transcript separates a tool call from its result.

        Without that pair the duration breakdown cannot book tool
        execution, and reporting it as 0 would read as "spent no time in
        tools" rather than "cannot tell".
        """
        return True

    @property
    def reports_output_tokens(self) -> bool:
        """Whether the transcript records output tokens per model turn.

        Without them the thinking/waiting split collapses to all waiting,
        which reads as "this engine generates no tokens".
        """
        return True

    @property
    def reports_cache_usage(self) -> bool:
        """Whether the transcript records per-request cache read/creation.

        Retries are inferred from those numbers alone, so without them the
        verdict column is always empty rather than "no retry".
        """
        return True


def claude_project_slug(workdir: Path) -> str:
    """The directory name Claude Code derives from a work directory.

    `/` and `.` in the absolute path become `-`. Both the session transcript
    and the memory directory sit under `<home>/.claude/projects/<this slug>`, so
    the rule is named once here (engine/claude.py prepare()).
    """
    return str(workdir).replace("/", "-").replace(".", "-")


class ClaudeTranscriptReader(SessionTranscriptReader):
    """Reads the jsonl session transcript the Claude Code CLI writes.

    Path: <home>/.claude/projects/<slugified workdir>/<session_id>.jsonl.
    The slug replaces "/" and "." in the absolute workdir path with "-".
    """

    def __init__(self, workdir: Path, home: Path | None = None) -> None:
        self._workdir = workdir
        self._home = home or Path.home()

    def transcript_path(self, session_id: str) -> Path:
        # The CLI builds the slug from the symlink-resolved real path (/tmp ->
        # /private/tmp). If nothing exists at the recorded path, use the real-path slug.
        path = self._path_for(self._workdir, session_id)
        if not path.exists():
            try:
                real = self._path_for(Path(self._workdir).resolve(), session_id)
            except OSError:
                return path
            if real.exists():
                return real
        return path

    def _path_for(self, workdir: Path, session_id: str) -> Path:
        slug = claude_project_slug(workdir)
        return self._home / ".claude" / "projects" / slug / f"{session_id}.jsonl"

    def read(self, session_id: str) -> list[TranscriptEvent]:
        path = self.transcript_path(session_id)
        events: list[TranscriptEvent] = []
        # Sorted before parsing, not after — see CodexTranscriptReader.read()'s
        # docstring for why merge-sensitive readers need this order.
        for ts, data in sorted(_read_timestamped_lines(path), key=lambda item: item[0]):
            message = data.get("message")
            if not isinstance(message, dict):
                continue
            kind, brief = self._classify_content(message.get("content"))
            raw_usage = message.get("usage")
            usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
            tokens = usage.get("output_tokens")
            input_tokens = usage.get("input_tokens")
            cache_creation = usage.get("cache_creation_input_tokens")
            cache_read = usage.get("cache_read_input_tokens")
            request_id = data.get("requestId")
            details = usage.get("output_tokens_details")
            thinking_tokens = details.get("thinking_tokens") if isinstance(details, dict) else None
            think_ms = data.get("thinkingDurationMs")
            tool_input_ms = data.get("toolInputStreamMs")
            events.append(TranscriptEvent(
                ts=ts,
                role=data.get("type"),
                kind=kind,
                brief=brief,
                output_tokens=int(tokens) if isinstance(tokens, (int, float)) else None,
                input_tokens=int(input_tokens) if isinstance(input_tokens, (int, float)) else None,
                cache_creation_tokens=int(cache_creation) if isinstance(cache_creation, (int, float)) else None,
                cache_read_tokens=int(cache_read) if isinstance(cache_read, (int, float)) else None,
                request_id=str(request_id) if request_id is not None else None,
                thinking_stream_sec=float(think_ms) / 1000 if isinstance(think_ms, (int, float)) else None,
                tool_input_stream_sec=(
                    float(tool_input_ms) / 1000 if isinstance(tool_input_ms, (int, float)) else None
                ),
                thinking_tokens=int(thinking_tokens) if isinstance(thinking_tokens, (int, float)) else None,
                sidechain=data.get("isSidechain") is True,
            ))
        return events

    def turn_tool_names(self, session_id: str, until_ts: float | None = None) -> tuple[str, ...] | None:
        """Names of the tools called since the last real user prompt.

        A real prompt is a user text that is neither a task-notification nor
        a Stop-hook feedback (those arrive mid-turn). Subagent lines count:
        a post made inside a Task still reached Slack. ``until_ts`` cuts the
        file at that time, for judging an earlier turn. None when the file is
        missing or empty.
        """
        path = self.transcript_path(session_id)
        lines = sorted(_read_timestamped_lines(path), key=lambda item: item[0])
        if not lines:
            return None
        names: list[str] = []
        for ts, data in lines:
            if until_ts is not None and ts > until_ts:
                break
            message = data.get("message")
            role = data.get("type")
            if not isinstance(message, dict) or role not in ("user", "assistant"):
                continue
            if role == "user":
                text = _text_of(message.get("content"), "text")
                if (
                    text and not data.get("isSidechain")
                    and not text.startswith((TASK_NOTIFICATION_PREFIX, "Stop hook feedback:"))
                ):
                    names = []
                continue
            content = message.get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    names.append(str(block.get("name") or ""))
        return tuple(names)

    def turn_subagent_names(self, session_id: str, since_ts: float) -> tuple[str, ...] | None:
        """subagent_type of each Agent/Task call made at or after since_ts, in
        call order. A call without subagent_type is the default agent and is
        named "general-purpose", as Claude Code does. None when the file is
        missing or empty, so the footer leaves the line out instead of saying none.
        """
        path = self.transcript_path(session_id)
        lines = _read_timestamped_lines(path)
        if not lines:
            return None
        names: list[str] = []
        for ts, data in sorted(lines, key=lambda item: item[0]):
            if ts < since_ts or data.get("type") != "assistant":
                continue
            message = data.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else []:
                if (
                    isinstance(block, dict) and block.get("type") == "tool_use"
                    and block.get("name") in ("Agent", "Task") and not is_planner_call("Agent", block.get("input"))
                ):
                    tool_input = block.get("input")
                    kind = tool_input.get("subagent_type") if isinstance(tool_input, dict) else None
                    names.append(str(kind or "general-purpose"))
        return tuple(names)

    #: Lowercase phrases of a tool_result that a hook or the permission layer
    #: refused. Plain "permission denied" is left out: a shell prints it for an
    #: ordinary failure.
    _BLOCK_PHRASES = (
        "hook error", "hook denied", "permission to use", "requested permissions",
        "doesn't want to proceed", "does not want to proceed",
        # Genuine tool-result denials finish_review already treats as real
        # (guard/finish_review.py _DENIED_RE): a configured deny rule, a
        # sandbox refusal. "permission denied" alone stays out above — a shell
        # prints it on ordinary failure.
        "has been denied", "rejected by user approval settings",
        "writing is blocked by",
    )

    @classmethod
    def _is_block_text(cls, text: str) -> bool:
        stripped = text.lstrip()
        if stripped.startswith("PreToolUse:"):
            return True
        if stripped.startswith("Exit code"):
            return False
        lowered = stripped.lower()
        return any(phrase in lowered for phrase in cls._BLOCK_PHRASES)

    def turn_tool_usage(
        self, session_id: str, since_ts: float,
    ) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
        """(called, blocked) tool names of the main thread at or after since_ts,
        one entry per call in call order. Blocked calls are tool_results with
        is_error whose text is a hook or permission refusal, matched back to
        the tool_use by id. None when the file is missing or empty.
        """
        path = self.transcript_path(session_id)
        lines = _read_timestamped_lines(path)
        if not lines:
            return None
        called: list[str] = []
        by_id: dict[str, str] = {}
        denied: list[str] = []
        for ts, data in sorted(lines, key=lambda item: item[0]):
            if ts < since_ts or data.get("isSidechain") is True:
                continue
            role = data.get("type")
            message = data.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if role not in ("assistant", "user") or not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if role == "assistant" and block.get("type") == "tool_use":
                    name = str(block.get("name") or "")
                    called.append(name)
                    by_id[str(block.get("id") or "")] = name
                elif role == "user" and block.get("type") == "tool_result" and block.get("is_error") is True:
                    body = block.get("content")
                    if isinstance(body, list):
                        body = " ".join(
                            str(part.get("text") or "") for part in body if isinstance(part, dict)
                        )
                    if isinstance(body, str) and self._is_block_text(body):
                        denied.append(by_id.get(str(block.get("tool_use_id") or ""), ""))
        return tuple(n for n in called if n), tuple(n for n in denied if n)

    def turn_blocked_calls(
        self, session_id: str, since_ts: float,
    ) -> tuple[BlockedToolCall, ...] | None:
        """Blocked main-thread tool calls at or after since_ts, in call order,
        each with its input and refusal reason. A call is blocked when its
        tool_result is an error whose text is a hook or permission refusal
        (_is_block_text). resolved marks a block a later non-error result
        followed, which needs no operator action. None when the file is
        missing or empty.
        """
        results = self._turn_results(session_id, since_ts)
        if results is None:
            return None
        last_success = max((r.order for r in results if not r.is_error), default=-1)
        return tuple(
            BlockedToolCall(tool=r.tool, tool_input=r.tool_input, reason=r.body, resolved=r.order < last_success)
            for r in results if r.is_error and self._is_block_text(r.body)
        )

    def turn_failed_calls(
        self, session_id: str, since_ts: float,
    ) -> tuple[FailedToolCall, ...] | None:
        """Main-thread tool calls at or after since_ts whose result is a plain
        failure, in call order. Claude Code writes a failed call as a
        tool_result block with is_error true; a failing Bash command reads
        "Exit code N" first. A result that starts "Exit code" with N != 0 is
        also a failure when is_error is missing. Hook and permission refusals
        are left out (turn_blocked_calls owns them). None when the file is
        missing or empty.
        """
        results = self._turn_results(session_id, since_ts)
        if results is None:
            return None
        return tuple(
            FailedToolCall(tool=r.tool, tool_input=r.tool_input, reason=r.body)
            for r in results
            if (r.is_error or _nonzero_exit(r.body)) and not self._is_block_text(r.body)
        )

    def turn_failed_tool_names(self, session_id: str, since_ts: float) -> tuple[str, ...] | None:
        """Names of the failed main-thread calls, one per call. A subagent call
        reads Agent(<subagent_type>), the default agent general-purpose."""
        failed = self.turn_failed_calls(session_id, since_ts)
        if failed is None:
            return None
        names: list[str] = []
        for call in failed:
            if call.tool in ("Agent", "Task"):
                kind = call.tool_input.get("subagent_type") if isinstance(call.tool_input, dict) else None
                names.append(f"Agent({kind or 'general-purpose'})")
            elif call.tool:
                names.append(call.tool)
        return tuple(names)

    def _turn_results(self, session_id: str, since_ts: float) -> list[_ToolResult] | None:
        """Every answered main-thread tool call at or after since_ts, in call
        order, with its input and flattened result text. One transcript read
        serves both the blocked and the failed extraction."""
        path = self.transcript_path(session_id)
        lines = _read_timestamped_lines(path)
        if not lines:
            return None
        order_by_id: dict[str, int] = {}
        call_by_id: dict[str, tuple[str, Mapping[str, Any]]] = {}
        order = 0
        results: list[_ToolResult] = []
        for ts, data in sorted(lines, key=lambda item: item[0]):
            if ts < since_ts or data.get("isSidechain") is True:
                continue
            role = data.get("type")
            message = data.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if role not in ("assistant", "user") or not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if role == "assistant" and block.get("type") == "tool_use":
                    call_id = str(block.get("id") or "")
                    order_by_id[call_id] = order
                    raw = block.get("input")
                    call_by_id[call_id] = (str(block.get("name") or ""), raw if isinstance(raw, dict) else {})
                    order += 1
                elif role == "user" and block.get("type") == "tool_result":
                    call_id = str(block.get("tool_use_id") or "")
                    if call_id not in order_by_id:
                        continue
                    body = block.get("content")
                    if isinstance(body, list):
                        body = " ".join(
                            str(part.get("text") or "") for part in body if isinstance(part, dict)
                        )
                    name, tool_input = call_by_id[call_id]
                    results.append(_ToolResult(
                        order=order_by_id[call_id], tool=name, tool_input=tool_input,
                        body=body if isinstance(body, str) else "", is_error=block.get("is_error") is True,
                    ))
        results.sort(key=lambda r: r.order)
        return results

    #: Lines are appended in time order, but parallel writers can interleave a
    #: little. Reading back from the end stops only once a line is this much
    #: older than the request, so a slightly out-of-order line is still kept.
    TIMING_LOOKBACK_SEC = 120.0

    def read_timing(self, session_id: str, since_ts: float | None = None) -> list[TimingEvent]:
        """Every main-thread line the time attribution needs, oldest first.

        Reads from the end of the file and stops past since_ts: a resumed
        session file holds every earlier request too, and this runs on every
        request, not only on slow ones.
        """
        path = self.transcript_path(session_id)
        try:
            raw_lines = path.read_text(errors="replace").splitlines()
        except OSError:
            return []
        events: list[TimingEvent] = []
        for raw_line in reversed(raw_lines):
            try:
                data = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            ts = _parse_iso_ts(data.get("timestamp"))
            if ts is None:
                continue
            if since_ts is not None and ts < since_ts:
                if ts < since_ts - self.TIMING_LOOKBACK_SEC:
                    break
                continue
            # A subagent's own lines sit inside the parent's Task call; the
            # parent's call/result pair already covers that wall time.
            if data.get("isSidechain") is True:
                continue
            events.append(self._timing_event(ts, data))
        # Back to file order before the stable sort: lines with one timestamp
        # (a tool result and its hook) must keep the order they were written in.
        events.reverse()
        events.sort(key=lambda event: event.ts)
        return events

    @staticmethod
    def _timing_event(ts: float, data: Mapping[str, Any]) -> TimingEvent:
        line_type = data.get("type")
        if line_type == "api-request":
            return TimingEvent(ts=ts, kind="api_request")
        if line_type == "system" and data.get("subtype") == "stop_hook_summary":
            infos = data.get("hookInfos")
            total_ms = sum(
                float(info.get("durationMs") or 0)
                for info in (infos if isinstance(infos, list) else [])
                if isinstance(info, dict) and isinstance(info.get("durationMs"), (int, float))
            )
            return TimingEvent(ts=ts, kind="hook", hook_sec=total_ms / 1000)
        if line_type == "attachment":
            attachment = data.get("attachment")
            attachment = attachment if isinstance(attachment, dict) else {}
            event = attachment.get("hookEvent")
            # The finish review is a Stop hook. A block sends the
            # model back to rewrite, and everything after it is that rewrite.
            if event == "Stop" and attachment.get("type") == "hook_blocking_error":
                return TimingEvent(ts=ts, kind="stop_block")
            duration = attachment.get("durationMs")
            # Stop hook times come once, on stop_hook_summary; counting the
            # attachment as well would book the same run twice.
            if event and event != "Stop" and isinstance(duration, (int, float)):
                return TimingEvent(ts=ts, kind="hook", hook_sec=float(duration) / 1000)
            return TimingEvent(ts=ts, kind="other")
        message = data.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        blocks = [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
        if line_type == "assistant":
            uses = tuple(
                (str(block.get("id") or ""), timing_tool_name(str(block.get("name") or "?"), block.get("input")))
                for block in blocks if block.get("type") == "tool_use"
            )
            message_id = message.get("id") if isinstance(message, dict) else None
            message_id = message_id if isinstance(message_id, str) else ""
            if uses:
                return TimingEvent(ts=ts, kind="tool_use", tool_uses=uses, message_id=message_id)
            return TimingEvent(ts=ts, kind="assistant", message_id=message_id)
        if line_type == "user":
            results = tuple(
                str(block.get("tool_use_id") or "")
                for block in blocks if block.get("type") == "tool_result"
            )
            if results:
                return TimingEvent(ts=ts, kind="tool_result", tool_results=results)
        return TimingEvent(ts=ts, kind="other")

    @staticmethod
    def _classify_content(content: Any) -> tuple[str | None, str]:
        kind: str | None = None
        brief = ""
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "tool_use":
                    kind = "tool_use"
                    arg = block.get("input") or {}
                    piece = (
                        arg.get("command") or arg.get("file_path") or arg.get("query")
                        or arg.get("pattern") or arg.get("statement") or ""
                    )
                    brief = f"{block.get('name', '?')} {str(piece)[:60]}".strip()
                elif block_type == "tool_result" and kind is None:
                    kind = "tool_result"
                elif block_type == "text" and kind is None:
                    kind = "text"
                elif block_type == "thinking" and kind is None:
                    kind = "thinking"
        return kind, brief


TASK_NOTIFICATION_PREFIX = "<task-notification>"


def _text_of(content: Any, block_type: str) -> str | None:
    """Joined text blocks of a message, or None when it holds none.

    A user message made only of tool_result blocks is not something a person
    or the harness said, so it reads as None here.
    """
    if isinstance(content, str):
        return content.strip() if block_type == "text" else None
    if not isinstance(content, list):
        return None
    pieces = [
        str(block.get("text") or "") for block in content
        if isinstance(block, dict) and block.get("type") == block_type
    ]
    return "\n".join(pieces).strip() if pieces else None


def recover_handoff_over_silence(path: Path) -> str | None:
    """The handoff text a background task-notification step buried in silence.

    Only the last text reaches the result event, so a recipient-tagged handoff
    followed by a task-notification step that ends on the silence marker is never
    posted.

    Reads only the segment after the last real user prompt (a user text that
    is not a task-notification). The earlier text is returned only when the
    segment ends on silence, the sole user messages between the two texts are
    task-notifications, and that earlier text is not silent and carries a
    recipient tag. A draft the harness or a person retracted has a real user
    message after it, so it never qualifies.
    """
    from ..core.markers import RECIPIENT_TAG_ANY
    from ..prompt.sections import is_silent

    # (role, text, is_notification) for every message that holds text.
    texts: list[tuple[str, str, bool]] = []
    for _ts, data in _read_timestamped_lines(path):
        if data.get("isSidechain"):
            continue
        message = data.get("message")
        role = data.get("type")
        if not isinstance(message, dict) or role not in ("user", "assistant"):
            continue
        text = _text_of(message.get("content"), "text")
        if not text:
            continue
        notification = role == "user" and text.startswith(TASK_NOTIFICATION_PREFIX)
        texts.append((role, text, notification))

    start = 0
    for index, (role, _text, notification) in enumerate(texts):
        if role == "user" and not notification:
            start = index + 1
    segment = texts[start:]
    assistant = [i for i, (role, _t, _n) in enumerate(segment) if role == "assistant"]
    if len(assistant) < 2 or not is_silent(segment[assistant[-1]][1]):
        return None
    earlier, last = assistant[-2], assistant[-1]
    between = segment[earlier + 1:last]
    if not between or not all(role == "user" and notification for role, _t, notification in between):
        return None
    draft = segment[earlier][1]
    if is_silent(draft) or not RECIPIENT_TAG_ANY.search(draft):
        return None
    return draft


class CodexTranscriptReader(SessionTranscriptReader):
    """Reads the jsonl rollout file the Codex CLI (`codex exec`) writes.

    Path: <sessions root>/<year>/<month>/<day>/rollout-<started
    at>-<session_id>.jsonl. The
    date-path prefix isn't derivable from session_id alone, so the
    file is located by searching for a name ending in the session_id
    rather than computed the way ClaudeTranscriptReader.transcript_path
    does.

    The sessions root is <codex_home>/sessions when a profile sets a
    custom CODEX_HOME (engine/environment.py's CodexEnvironmentPolicy),
    since that env var points codex at a directory that replaces
    ~/.codex outright rather than nesting under it — home/.codex/sessions
    would be the wrong root for that profile. Falls back to
    <home>/.codex/sessions, matching ClaudeTranscriptReader's convention,
    for a profile with no isolated CODEX_HOME.

    Unlike Claude, where one line carries both content and usage,
    Codex logs usage as a separate `token_usage_record` line that
    follows the response item(s) from the same model call. _merge_usage
    folds it onto the most recently read event so detect_retries() and
    SessionContextCalculator, both of which only look at role=="assistant"
    events, still see it. Raw lines are sorted by timestamp before this
    merge runs — the
    merge target is "the assistant event whose ts precedes this usage
    record", and only holds true if lines are visited in chronological
    order. A file whose lines arrive out of ts order would otherwise let
    _merge_usage attach usage to whatever line happened to be read last,
    not the one it actually followed in time.
    """

    def __init__(self, workdir: Path, home: Path | None = None, codex_home: Path | None = None) -> None:
        self._workdir = workdir
        self._home = home or Path.home()
        self._codex_home = codex_home

    def _sessions_dir(self) -> Path:
        if self._codex_home is not None:
            return self._codex_home / "sessions"
        return self._home / ".codex" / "sessions"

    def find_transcript_path(self, session_id: str) -> Path | None:
        sessions_dir = self._sessions_dir()
        if not sessions_dir.is_dir():
            return None
        matches = sorted(sessions_dir.rglob(f"*-{session_id}.jsonl"))
        return matches[-1] if matches else None

    def read(self, session_id: str) -> list[TranscriptEvent]:
        path = self.find_transcript_path(session_id)
        if path is None:
            return []
        events: list[TranscriptEvent] = []
        for ts, data in sorted(_read_timestamped_lines(path), key=lambda item: item[0]):
            top_type = data.get("type")
            payload = data.get("payload")
            if not isinstance(payload, dict):
                continue
            if top_type == "token_usage_record":
                self._merge_usage(events, payload)
                continue
            if top_type != "response_item":
                continue
            event = self._event_from_response_item(ts, payload)
            if event is not None:
                events.append(event)
        return events

    def read_timing(self, session_id: str, since_ts: float | None = None) -> list[TimingEvent]:
        """Timing events with the call ids rollout lines carry.

        One model response writes its tool calls back to back before any
        output, so the calls between two outputs share a message id.
        """
        path = self.find_transcript_path(session_id)
        if path is None:
            return []
        events: list[TimingEvent] = []
        response_seq = 0
        in_call_batch = False
        for ts, data in sorted(_read_timestamped_lines(path), key=lambda item: item[0]):
            payload = data.get("payload")
            if data.get("type") != "response_item" or not isinstance(payload, dict):
                continue
            if since_ts is not None and ts < since_ts:
                continue
            parsed = self._event_from_response_item(ts, payload)
            if parsed is None:
                continue
            if parsed.kind == "tool_use":
                if not in_call_batch:
                    response_seq += 1
                in_call_batch = True
                call_id = str(payload.get("call_id") or f"#{len(events)}")
                name = parsed.brief.split(" ", 1)[0] if parsed.brief else "?"
                events.append(TimingEvent(
                    ts=ts, kind="tool_use", tool_uses=((call_id, name),), message_id=f"r{response_seq}",
                ))
                continue
            in_call_batch = False
            if parsed.kind == "tool_result":
                result_id = payload.get("call_id")
                events.append(TimingEvent(
                    ts=ts, kind="tool_result", tool_results=(str(result_id),) if result_id else (),
                ))
            else:
                events.append(TimingEvent(ts=ts, kind="assistant" if parsed.role == "assistant" else "other"))
        return events

    def turn_tool_usage(
        self, session_id: str, since_ts: float,
    ) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
        """(called, blocked) tool names at or after since_ts, one per call.

        Codex exposes a single `exec` tool, so the names are all exec. The
        rollout records no hook refusals, so blocked is always empty.
        """
        path = self.find_transcript_path(session_id)
        if path is None:
            return None
        called: list[str] = []
        for ts, data in sorted(_read_timestamped_lines(path), key=lambda item: item[0]):
            payload = data.get("payload")
            if ts < since_ts or data.get("type") != "response_item" or not isinstance(payload, dict):
                continue
            if payload.get("type") in ("custom_tool_call", "function_call"):
                namespace = payload.get("namespace")
                name = str(payload.get("name") or "?")
                called.append(f"{namespace}.{name}" if namespace else name)
        return tuple(called), ()

    def turn_model(self, session_id: str, since_ts: float) -> str | None:
        """Model of the last turn_context at or after since_ts; `codex exec
        --json` events carry no model name, the rollout does."""
        path = self.find_transcript_path(session_id)
        if path is None:
            return None
        model: str | None = None
        for ts, data in sorted(_read_timestamped_lines(path), key=lambda item: item[0]):
            payload = data.get("payload")
            if ts < since_ts or data.get("type") != "turn_context" or not isinstance(payload, dict):
                continue
            value = payload.get("model")
            if isinstance(value, str) and value:
                model = value
        return model

    @staticmethod
    def _event_from_response_item(ts: float, payload: Mapping[str, Any]) -> TranscriptEvent | None:
        item_type = payload.get("type")
        if item_type == "message":
            return TranscriptEvent(ts=ts, role=payload.get("role"), kind="text", brief="", output_tokens=None)
        if item_type == "reasoning":
            return TranscriptEvent(ts=ts, role="assistant", kind="thinking", brief="", output_tokens=None)
        if item_type == "custom_tool_call":
            brief = CodexTranscriptReader._tool_call_brief(payload.get("name"), payload.get("input"))
            return TranscriptEvent(ts=ts, role="assistant", kind="tool_use", brief=brief, output_tokens=None)
        if item_type == "function_call":
            brief = CodexTranscriptReader._tool_call_brief(
                payload.get("name"), payload.get("arguments"), namespace=payload.get("namespace"),
            )
            return TranscriptEvent(ts=ts, role="assistant", kind="tool_use", brief=brief, output_tokens=None)
        if item_type in ("custom_tool_call_output", "function_call_output"):
            return TranscriptEvent(ts=ts, role="user", kind="tool_result", brief="", output_tokens=None)
        return None

    @staticmethod
    def _tool_call_brief(name: Any, arg: Any, namespace: Any = None) -> str:
        label = f"{namespace}.{name}" if namespace else str(name or "?")
        return f"{label} {str(arg or '')[:60]}".strip()

    @staticmethod
    def _merge_usage(events: list[TranscriptEvent], payload: Mapping[str, Any]) -> None:
        if not events:
            return
        raw_usage = payload.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        if not usage:
            return
        # Same key names as codex.py's CODEX_USAGE_KEY_MAP, read from a
        # different event shape (token_usage_record instead of
        # turn.completed) — sharing the map keeps the two from drifting
        # if Codex ever renames one of these keys.
        output_tokens = usage.get(CODEX_USAGE_KEY_MAP["output_tokens"])
        input_tokens = usage.get(CODEX_USAGE_KEY_MAP["input_tokens"])
        cache_creation = usage.get(CODEX_USAGE_KEY_MAP["cache_creation_tokens"])
        cache_read = usage.get(CODEX_USAGE_KEY_MAP["cache_read_tokens"])
        request_id = payload.get("response_id")
        last = events[-1]
        events[-1] = replace(
            last,
            output_tokens=int(output_tokens) if isinstance(output_tokens, (int, float)) else last.output_tokens,
            input_tokens=int(input_tokens) if isinstance(input_tokens, (int, float)) else last.input_tokens,
            cache_creation_tokens=(
                int(cache_creation) if isinstance(cache_creation, (int, float)) else last.cache_creation_tokens
            ),
            cache_read_tokens=int(cache_read) if isinstance(cache_read, (int, float)) else last.cache_read_tokens,
            request_id=str(request_id) if request_id is not None else last.request_id,
        )


#: step_type values seen in real conversation DBs. The format is internal to
#: the Antigravity CLI and undocumented, so an unknown value is kept as a
#: plain assistant turn rather than dropped.
GEMINI_USER_STEP = 14
GEMINI_MODEL_STEP = 15
GEMINI_TOOL_STEP = 132

#: protobuf caps a varint at 64 bits, which is 10 bytes. Anything longer is
#: corrupt, and without the cap a garbled run reads as an absurd number
#: instead of failing.
MAX_VARINT_BYTES = 10


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    value = shift = 0
    for read in range(MAX_VARINT_BYTES):
        if pos >= len(data):
            break
        byte = data[pos]
        # The tenth byte carries the top bit of a 64-bit value, so anything
        # above 0x01 there overflows — length alone doesn't bound it.
        if read == MAX_VARINT_BYTES - 1 and byte > 0x01:
            break
        value |= (byte & 0x7F) << shift
        pos += 1
        if not byte & 0x80:
            return value, pos
        shift += 7
    raise ValueError("varint 이 끝나지 않았다")


def _as_signed64(value: int) -> int:
    """protobuf writes a negative int64 as its two's-complement varint."""
    return value - (1 << 64) if value >= 1 << 63 else value


def _gemini_step_ts(metadata: bytes | None) -> float | None:
    """Reads the protobuf Timestamp field 1 of metadata.

    Found by field number rather than by position: protobuf does not
    promise an order, so reading the head byte would drop every row the
    day the CLI adds a field before this one. Only the seconds are taken
    — the rest of metadata is the tool payload and an opaque blob, and
    reverse-engineering those adds a second thing to break per CLI update
    for no extra signal.

    Seconds and nanos are both read: truncating to whole seconds pushed
    every step onto a second boundary, and the gaps then summed past the total
    span.
    """
    if not metadata:
        return None
    inner = _proto_field(metadata, 1)
    if not inner:
        return None
    try:
        seconds = _proto_varint_field(inner, 1)
        nanos = _proto_varint_field(inner, 2)
    except ValueError:
        return None
    # `is None` rather than falsy: epoch 0 is a real time, and dropping it
    # would silently lose a whole session.
    if seconds is None:
        return None
    return float(_as_signed64(seconds)) + (_as_signed64(nanos) / 1e9 if nanos is not None else 0.0)


def _proto_field(data: bytes, field: int) -> bytes | None:
    """The first length-delimited field with that number, or None.

    A declared length past the end of the buffer means the value is
    truncated; returning what is there would pass a cut-off value off as
    whole. Groups (wire types 3 and 4) are deprecated and the CLI does not
    use them — meeting one stops the scan rather than guessing its extent.
    """
    pos = 0
    while pos < len(data):
        try:
            tag, pos = _read_varint(data, pos)
        except ValueError:
            return None
        wire = tag & 0x07
        if wire == 2:
            try:
                length, pos = _read_varint(data, pos)
            except ValueError:
                return None
            if pos + length > len(data):
                return None
            chunk = data[pos : pos + length]
            if tag >> 3 == field:
                return chunk
            pos += length
        elif wire == 0:
            try:
                _, pos = _read_varint(data, pos)
            except ValueError:
                return None
        elif wire == 5:
            pos += 4
        elif wire == 1:
            pos += 8
        else:
            return None
    return None


def _proto_varint_field(data: bytes, field: int) -> int | None:
    """The first varint field with that number. Raises on a corrupt varint."""
    pos = 0
    while pos < len(data):
        tag, pos = _read_varint(data, pos)
        wire = tag & 0x07
        if wire == 0:
            value, pos = _read_varint(data, pos)
            if tag >> 3 == field:
                return value
        elif wire == 2:
            length, pos = _read_varint(data, pos)
            if pos + length > len(data):
                return None
            pos += length
        elif wire == 5:
            pos += 4
        elif wire == 1:
            pos += 8
        else:
            return None
    return None


#: step_payload nests the tool call as field 5 -> field 4, and the name is
#: field 2 of that (field 1 is the call id). There is no published schema to
#: check this against.
GEMINI_TOOL_PATH = (5, 4, 2)


def _gemini_tool_brief(payload: bytes | None) -> str:
    if not payload:
        return ""
    data: bytes | None = payload
    for field in GEMINI_TOOL_PATH:
        if data is None:
            return ""
        data = _proto_field(data, field)
    if data is None:
        return ""
    try:
        return data.decode()
    except UnicodeDecodeError:
        return ""


class GeminiTranscriptReader(SessionTranscriptReader):
    """Reads the sqlite conversation the Antigravity CLI (gemini) writes.

    Path: <home>/.gemini/antigravity-cli/conversations/<session_id>.db,
    where session_id is the conversation_id the engine returns
    (engine/gemini.py).

    The format is internal to the CLI and undocumented, so this reads the
    least it can: one timestamp and one step kind per row. A row it cannot
    read is dropped rather than raised on, and a run where most rows are
    dropped logs a warning -- silently returning nothing would look exactly
    like the state this reader was written to fix.
    """

    #: Below this ratio of readable rows the format is assumed to have changed.
    MIN_READABLE_RATIO = 0.5

    #: How long to wait on a lock the running CLI holds. The report is
    #: already late by definition; waiting sqlite's 5s default adds to that.
    LOCK_TIMEOUT_SEC = 1.0

    def __init__(self, workdir: Path, home: Path | None = None) -> None:
        self._workdir = workdir
        self._home = home or Path.home()

    def transcript_path(self, session_id: str) -> Path:
        return self._home / ".gemini" / "antigravity-cli" / "conversations" / f"{session_id}.db"

    @property
    def splits_tool_time(self) -> bool:
        # One step holds both the call and its result, so the gap between
        # them is not in the record at all.
        return False

    @property
    def reports_output_tokens(self) -> bool:
        # Neither steps, gen_metadata nor executor_metadata carries a token
        # count.
        return False

    @property
    def reports_cache_usage(self) -> bool:
        # No usage numbers at all, so detect_retries() has nothing to work with.
        return False

    def read(self, session_id: str) -> list[TranscriptEvent]:
        path = self.transcript_path(session_id)
        if not path.exists():
            return []
        try:
            rows = self._rows(path)
        except Exception as exc:  # noqa: BLE001 — contract: never raise
            log.warning("제미나이 대화 기록을 읽지 못했다 %s : %s", session_id[:8], exc)
            return []

        events: list[TranscriptEvent] = []
        for step_type, metadata, payload in rows:
            ts = _gemini_step_ts(metadata)
            if ts is None:
                continue
            role, kind = self._role_kind(step_type)
            brief = _gemini_tool_brief(payload) if kind == "tool_use" else ""
            events.append(
                TranscriptEvent(ts=ts, role=role, kind=kind, brief=brief, output_tokens=None)
            )

        if rows and len(events) < len(rows) * self.MIN_READABLE_RATIO:
            log.warning(
                "제미나이 기록 형식이 바뀐 것으로 보인다. %d개 중 %d개만 읽었다 : %s",
                len(rows), len(events), session_id[:8],
            )
        return events

    def _rows(self, path: Path) -> list[tuple[int, bytes | None, bytes | None]]:
        # Read-only URI so a live CLI writing the same file isn't blocked.
        # The short timeout keeps a lock held by that CLI from stalling the
        # report; a timeout surfaces as the unreadable-file warning like any
        # other failure.
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=self.LOCK_TIMEOUT_SEC)
        with contextlib.closing(conn) as con:
            return [
                (int(step_type), metadata, payload)
                for step_type, metadata, payload in con.execute(
                    "select step_type, metadata, step_payload from steps order by `idx`"
                )
            ]

    @staticmethod
    def _role_kind(step_type: int) -> tuple[str, str]:
        if step_type == GEMINI_USER_STEP:
            return "user", "text"
        if step_type == GEMINI_TOOL_STEP:
            return "assistant", "tool_use"
        return "assistant", "text"


class NullTranscriptReader(SessionTranscriptReader):
    """Always returns an empty list — the default for an unregistered engine name.

    An unregistered name is treated the same as a genuinely
    transcript-less engine: a duration-breakdown failure shouldn't
    wreck handling of an already-completed request (see
    TranscriptReaderRegistry).
    """

    def __init__(self, workdir: Path, home: Path | None = None, spec: EngineSpec | None = None) -> None:
        self._workdir = workdir
        self._home = home

    def read(self, session_id: str) -> list[TranscriptEvent]:
        return []


#: Takes a workdir, a home dir, and the engine's own EngineSpec (or None,
#: for a caller that doesn't have one) and produces a reader. Home is
#: threaded through separately from spec so tests can set up a transcript
#: without touching the real home dir — without that, "didn't look" and
#: "looked and found nothing" are indistinguishable. spec carries the
#: engine-specific home path (e.g. CODEX_HOME) that Engine's own
#: EngineEnvironmentPolicy actually points the CLI at — without it, a
#: reader for an isolated profile looks in the wrong place, since it
#: never sees where the engine process itself was told to write.
ReaderFactory = Callable[[Path, "Path | None", "EngineSpec | None"], SessionTranscriptReader]

#: The shape factories had before spec was added. Still accepted by register().
LegacyReaderFactory = Callable[[Path, "Path | None"], SessionTranscriptReader]


def _adapt_factory(factory: ReaderFactory | LegacyReaderFactory) -> ReaderFactory:
    """Wraps a factory that predates the spec argument so it isn't called with
    three arguments and raised as a TypeError at request time.
    """
    try:
        parameters = list(inspect.signature(factory).parameters.values())
    except (TypeError, ValueError):
        # Builtins and C callables have no introspectable signature; assume current shape.
        return cast(ReaderFactory, factory)
    if any(p.kind is p.VAR_POSITIONAL or p.kind is p.VAR_KEYWORD for p in parameters):
        return cast(ReaderFactory, factory)
    positional = [p for p in parameters if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    if len(positional) >= 3:
        return cast(ReaderFactory, factory)
    legacy = cast(LegacyReaderFactory, factory)
    return lambda workdir, home, spec: legacy(workdir, home)


def _claude_reader_factory(workdir: Path, home: Path | None, spec: EngineSpec | None) -> SessionTranscriptReader:
    # ClaudeEnvironmentPolicy's HOME_ENV_VAR is "HOME" itself (not a
    # claude-specific var), so spec.home_dir *is* the effective $HOME the
    # CLI actually ran under — exactly what ClaudeTranscriptReader's `home`
    # parameter already means. Falls back to the caller-supplied home
    # (defaulting further to Path.home() inside the reader) when the spec
    # sets none, e.g. a bot with no per-bot isolation configured.
    effective_home = spec.home_dir if spec is not None and spec.home_dir is not None else home
    return ClaudeTranscriptReader(workdir, home=effective_home)


def _codex_reader_factory(workdir: Path, home: Path | None, spec: EngineSpec | None) -> SessionTranscriptReader:
    codex_home = spec.home_dir if spec is not None else None
    return CodexTranscriptReader(workdir, home=home, codex_home=codex_home)


def _gemini_reader_factory(workdir: Path, home: Path | None, spec: EngineSpec | None) -> SessionTranscriptReader:
    # GeminiEnvironmentPolicy overwrites HOME itself, so spec.home_dir is the
    # effective $HOME the CLI ran under -- same shape as claude.
    effective_home = spec.home_dir if spec is not None and spec.home_dir is not None else home
    return GeminiTranscriptReader(workdir, home=effective_home)


def _null_reader_factory(workdir: Path, home: Path | None, spec: EngineSpec | None) -> SessionTranscriptReader:
    return NullTranscriptReader(workdir, home, spec)


class TranscriptReaderRegistry:
    """Registry of session-transcript readers by engine name.

    Same shape as engine/environment.py's
    EngineEnvironmentPolicyRegistry. Hardcoding engine kinds in code
    would keep callers from plugging in their own engine's transcript
    format.

    An unknown engine gets an empty transcript instead of an
    exception, unlike the environment policy registry, where a missing
    policy is dangerous enough to fail loudly. This one only feeds
    duration breakdown, where a failure shouldn't wreck handling of an
    already-completed request — same reason SessionTranscriptReader's
    contract never raises.
    """

    def __init__(self) -> None:
        # A factory just needs to take (workdir, home, spec) and return a
        # reader — not restricted to a class, since constructor args vary
        # per reader. Whoever registers one wraps that difference in a
        # function, lambda, or partial.
        self._factories: dict[str, ReaderFactory] = {
            "claude": _claude_reader_factory,
            "codex": _codex_reader_factory,
            "gemini": _gemini_reader_factory,
        }

    def register(self, name: str, factory: ReaderFactory | LegacyReaderFactory) -> None:
        self._factories[name] = _adapt_factory(factory)

    def create(
        self, name: str, workdir: Path, home: Path | None = None, *, spec: EngineSpec | None = None,
    ) -> SessionTranscriptReader:
        """spec is keyword-only so it can't be dropped by position. Omitting it
        makes the reader fall back to the default home, which is wrong for an
        isolated profile — pass the EngineSpec of the engine whose transcript
        this is.
        """
        factory = self._factories.get(name, _null_reader_factory)
        return factory(workdir, home, spec)

    def known_names(self) -> list[str]:
        return sorted(self._factories)
