"""Per-worker duration, tool count and tool cap for one request.

The session transcript's main thread holds one tool result per subagent call,
and that result carries the worker's own hand-back usage: wall time, tool count
and the model that answered. The worker's own file under `<session>/subagents/`
adds which tool ran longest and whether the turn-budget guard refused a tool.
This is the data behind the report when Langfuse cannot be read.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config.default_agents import default_agents
from ..core.errors import ConfigError
from ..engine.transcript import _read_timestamped_lines as _timestamped_lines

log = logging.getLogger(__name__)

#: Slack after the request end for a worker result stamped just past it.
_END_MARGIN_SEC = 5.0

_BRIEF_CHARS = 60

_CHECK_WAIT_RE = re.compile(r"\bgh\s+(?:pr\s+checks|run\s+watch)\b")

_TURN_BUDGET_MARK = "[가드: turn_budget]"

#: The cap line in a worker's instructions.
_TOOL_CAP_RE = re.compile(r"도구 호출은\s*(\d+)\s*회 이내")

#: Maps a worker type to its tool-call cap, None when unknown.
ToolCapLookup = Callable[[str], int | None]


@dataclass(frozen=True)
class WorkerTool:
    name: str
    brief: str
    sec: float


@dataclass(frozen=True)
class WorkerRun:
    agent_id: str
    agent_type: str
    model: str
    duration_sec: float
    end_ts: float
    tool_uses: int
    output_tokens: int
    tool_cap: int | None = None
    longest_tool: WorkerTool | None = None
    budget_blocks: int = 0
    """Tool calls the turn-budget guard refused inside this worker."""
    check_wait_sec: float = 0.0
    """Longest single wait on PR checks or a CI run inside this worker."""

    @property
    def start_ts(self) -> float:
        return self.end_ts - self.duration_sec

    @property
    def hit_tool_cap(self) -> bool:
        return self.tool_cap is not None and self.tool_uses >= self.tool_cap


def tool_cap_from_prompt(prompt: str) -> int | None:
    match = _TOOL_CAP_RE.search(prompt)
    return int(match.group(1)) if match else None


class ToolCapResolver:
    """Reads a worker's cap from the instructions it runs with: the bot's own
    copy in `agents_dir` first, then the packaged default."""

    def __init__(self, agents_dir: Path | None = None) -> None:
        self._agents_dir = agents_dir

    def __call__(self, agent_type: str) -> int | None:
        if not re.fullmatch(r"[\w-]+", agent_type):
            return None
        if self._agents_dir is not None:
            try:
                text = (self._agents_dir / f"{agent_type}.md").read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                text = ""
            if text:
                return tool_cap_from_prompt(text)
        definition = default_agents().get(agent_type)
        return tool_cap_from_prompt(definition.prompt) if definition is not None else None


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def read_worker_runs(
    transcript: Path, since_ts: float | None, until_ts: float | None, cap_of: ToolCapLookup | None = None,
) -> tuple[WorkerRun, ...]:
    """Workers whose result landed inside the request window, earliest start first."""
    runs: list[WorkerRun] = []
    for ts, data in _timestamped_lines(transcript):
        if since_ts is not None and ts < since_ts:
            continue
        if until_ts is not None and ts > until_ts + _END_MARGIN_SEC:
            continue
        result = data.get("toolUseResult")
        if not isinstance(result, Mapping) or "agentId" not in result:
            continue
        duration_ms = _number(result.get("totalDurationMs"))
        if duration_ms is None:
            continue
        agent_id = str(result["agentId"])
        agent_type = str(result.get("agentType") or "")
        usage = result.get("usage")
        tokens = _number(usage.get("output_tokens")) if isinstance(usage, Mapping) else None
        uses = _number(result.get("totalToolUseCount"))
        facts = _read_worker_file(transcript, agent_id)
        runs.append(WorkerRun(
            agent_id=agent_id, agent_type=agent_type,
            model=str(result.get("resolvedModel") or _meta_model(transcript, agent_id)),
            duration_sec=duration_ms / 1000, end_ts=ts,
            tool_uses=int(uses or 0), output_tokens=int(tokens or 0),
            tool_cap=cap_of(agent_type) if cap_of is not None and agent_type else None,
            longest_tool=facts.longest, budget_blocks=facts.blocks, check_wait_sec=facts.check_wait_sec,
        ))
    return tuple(sorted(runs, key=lambda run: run.start_ts))


def read_worker_runs_of(
    reader: object, session_id: str, started: float | None, elapsed_sec: float, cap_of: ToolCapLookup | None,
) -> tuple[WorkerRun, ...]:
    """Workers of one request through a transcript reader; empty when the request start is unknown
    (the whole session would not be this request) or the format has no such file."""
    if started is None:
        return ()
    path_of = getattr(reader, "transcript_path", None) or getattr(reader, "find_transcript_path", None)
    path = path_of(session_id) if callable(path_of) else None
    if path is None or not Path(path).exists():
        return ()
    try:
        return read_worker_runs(Path(path), started, started + elapsed_sec, cap_of)
    except (OSError, ValueError, ConfigError) as exc:
        log.warning("작업자 사용량을 읽지 못했다 %s : %s", session_id[:8], type(exc).__name__)
        return ()


def _worker_path(transcript: Path, agent_id: str, suffix: str) -> Path:
    return transcript.with_suffix("") / "subagents" / f"agent-{agent_id}{suffix}"


def _meta_model(transcript: Path, agent_id: str) -> str:
    try:
        meta = json.loads(_worker_path(transcript, agent_id, ".meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(meta.get("model") or "") if isinstance(meta, dict) else ""


def _blocks(data: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    message = data.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    return [block for block in content if isinstance(block, Mapping)] if isinstance(content, list) else []


def _tool_brief(name: str, tool_input: Any) -> str:
    arg = tool_input if isinstance(tool_input, Mapping) else {}
    piece = arg.get("command") or arg.get("file_path") or arg.get("query") or arg.get("pattern") or ""
    return f"{name} {str(piece)[:_BRIEF_CHARS]}".strip().replace("\n", " ")


@dataclass
class _WorkerFileFacts:
    longest: WorkerTool | None = None
    blocks: int = 0
    check_wait_sec: float = 0.0


def _waits_on_checks(tool_input: Any) -> bool:
    command = tool_input.get("command") if isinstance(tool_input, Mapping) else None
    return isinstance(command, str) and _CHECK_WAIT_RE.search(command) is not None


def _read_worker_file(transcript: Path, agent_id: str) -> _WorkerFileFacts:
    """Longest tool call, guard refusals and CI waits in one worker's own file."""
    started: dict[str, tuple[float, str, str, bool]] = {}
    facts = _WorkerFileFacts()
    lines = _timestamped_lines(_worker_path(transcript, agent_id, ".jsonl"))
    for ts, data in sorted(lines, key=lambda item: item[0]):
        for block in _blocks(data):
            kind = block.get("type")
            if kind == "tool_use":
                name = str(block.get("name") or "?")
                tool_input = block.get("input")
                started[str(block.get("id"))] = (
                    ts, name, _tool_brief(name, tool_input), _waits_on_checks(tool_input),
                )
            elif kind == "tool_result":
                if block.get("is_error") and _TURN_BUDGET_MARK in str(block.get("content")):
                    facts.blocks += 1
                begun = started.get(str(block.get("tool_use_id")))
                if begun is None:
                    continue
                took = ts - begun[0]
                if facts.longest is None or took > facts.longest.sec:
                    facts.longest = WorkerTool(name=begun[1], brief=begun[2], sec=took)
                if begun[3]:
                    facts.check_wait_sec = max(facts.check_wait_sec, took)
    return facts
