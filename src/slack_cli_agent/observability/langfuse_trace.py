"""Subagent and tool timings for one session, read from the Langfuse trace store.

The session transcript only holds the main thread: a subagent's own lines are
marked as a sidechain and its wall time collapses into the parent's single tool
call. The Stop/SessionEnd hook that ships turns to Langfuse keeps each subagent
as its own span with its model calls and tool calls underneath, so that is where
the breakdown's missing half is.

Read over ClickHouse rather than the public API: the per-event rows the
breakdown needs (`events_core`) live there, one query answers all of it, and no
API key has to be handed to the bot process. The command is configurable so the
store can sit behind `docker exec`, a local client, or neither.

Every failure returns None. A slow-request report that cannot reach Langfuse
still has the transcript-based split to publish.
"""

from __future__ import annotations

import logging
import math
import re
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..config.settings import RuntimeSettings

log = logging.getLogger(__name__)

#: Shell words that run a ClickHouse query passed as the final argument.
DEFAULT_QUERY_COMMAND: tuple[str, ...] = (
    "docker", "exec", "langfuse-clickhouse-1", "clickhouse-client", "--multiquery", "-q",
)


@dataclass(frozen=True)
class SubagentSpan:
    name: str
    wall_sec: float
    llm_calls: int
    llm_sec: float
    output_tokens: int
    cache_read_tokens: int
    tool_calls: int
    tool_sec: float


@dataclass(frozen=True)
class ToolTotal:
    scope: str
    """Label for where the call ran: the main thread or inside a subagent."""
    name: str
    calls: int
    total_sec: float
    max_sec: float


@dataclass(frozen=True)
class GenerationTotal:
    scope: str
    calls: int
    total_sec: float
    output_tokens: int
    cache_read_tokens: int


_NO_ROWS_NOTE = "랭퓨즈에 이 요청 구간의 기록이 없습니다"


@dataclass(frozen=True)
class TraceLookup:
    """A trace read, or the one-line reason there is none."""

    trace: LangfuseTrace | None
    unavailable: str = ""

    @property
    def empty(self) -> bool:
        """The query ran fine and matched nothing, so a later read may find rows."""
        return self.trace is None and self.unavailable == _NO_ROWS_NOTE


@dataclass(frozen=True)
class LangfuseTrace:
    subagents: tuple[SubagentSpan, ...]
    tools: tuple[ToolTotal, ...]
    generations: tuple[GenerationTotal, ...]

    @property
    def subagent_wall_sec(self) -> float:
        """Wall time of the longest subagent — they run concurrently, so the
        sum of their durations is not elapsed time.
        """
        return max((span.wall_sec for span in self.subagents), default=0.0)

    @property
    def subagent_llm_sec(self) -> float:
        return sum(span.llm_sec for span in self.subagents)

    @property
    def subagent_output_tokens(self) -> int:
        return sum(span.output_tokens for span in self.subagents)

    def scope_generation(self, scope: str) -> GenerationTotal | None:
        for total in self.generations:
            if total.scope == scope:
                return total
        return None


#: Slack on both ends of the request window. The hook stamps events from the
#: engine's own clock, which drifts from the request bounds by fractions of a
#: second; a cut exactly at the boundary drops the first call.
_CLOCK_SKEW_MARGIN_SEC = 2.0

#: How long a report waits for the trace to land. The report is built while the
#: session is still closing, and the hook that ships the turn to Langfuse runs
#: on that same close, a few seconds later.
INGEST_WAIT_SEC = 20.0

#: Pause between re-reads while waiting for the trace to land.
INGEST_POLL_SEC = 2.0

#: Rows kept per SELECT. A session has a handful of subagents, tool names and
#: scopes; the cap only bounds a runaway result.
_ROW_LIMIT = 200

#: Server-side memory cap for one query, in bytes.
_MAX_MEMORY_BYTES = 1_000_000_000

#: The server aborts this many seconds before the client gives up, so the
#: query stops even when the `docker exec` wrapper is killed first.
_SERVER_TIMEOUT_HEADROOM_SEC = 2.0

_STDERR_LOG_CHARS = 80

_CREDENTIAL = re.compile(
    r"([\w-]*(?:password|passwd|secret|key|token)[\w-]*)(?:\s*[=:]\s*|\s+)\S+",
    re.IGNORECASE,
)
# ClickHouse echoes the failing query in its errors.
_QUERY_ECHO = re.compile(r"\b(?:SELECT|WITH|FROM)\b.*", re.IGNORECASE | re.DOTALL)


def _safe_stderr(text: str) -> str:
    """Stderr cut for logging: query echo dropped, credentials masked."""
    text = _QUERY_ECHO.sub("", text.strip())
    text = _CREDENTIAL.sub(r"\1=***", text)
    return text[:_STDERR_LOG_CHARS]


def _server_timeout_sec(client_timeout_sec: float) -> int:
    """max_execution_time, always below the client timeout."""
    return max(1, int(client_timeout_sec - _SERVER_TIMEOUT_HEADROOM_SEC))


#: Repeated at the head of each statement: a WITH clause is scoped to its own
#: statement, so the three cannot share one.
_SCOPED = """
WITH scoped AS (
    SELECT span_id, parent_span_id, name, type, start_time, end_time, usage_details
    FROM events_core
    WHERE session_id = {session:String} AND is_deleted = 0
      AND start_time BETWEEN {since:DateTime64(3)} AND {until:DateTime64(3)}
      AND (end_time IS NULL OR end_time <= {until:DateTime64(3)})
),
sub AS (SELECT span_id, name FROM scoped WHERE type = 'SPAN' AND name LIKE 'Subagent:%')
"""

_QUERY = (_SCOPED + """
SELECT 'SUB' AS section, span.name, round(span.wall, 1), gen.calls, round(gen.sec, 1),
       gen.out_tok, gen.cache_read, tool.calls, round(tool.sec, 1)
FROM (
    SELECT span_id, name, dateDiff('millisecond', start_time, end_time) / 1000 AS wall
    FROM scoped WHERE type = 'SPAN' AND name LIKE 'Subagent:%'
) AS span
LEFT JOIN (
    SELECT parent_span_id AS pid, count() AS calls,
           sum(dateDiff('millisecond', start_time, end_time)) / 1000 AS sec,
           sum(usage_details['output']) AS out_tok,
           sum(usage_details['cache_read_input_tokens']) AS cache_read
    FROM scoped WHERE type = 'GENERATION' GROUP BY pid
) AS gen ON gen.pid = span.span_id
LEFT JOIN (
    SELECT parent_span_id AS pid, count() AS calls,
           sum(dateDiff('millisecond', start_time, end_time)) / 1000 AS sec
    FROM scoped WHERE type = 'TOOL' GROUP BY pid
) AS tool ON tool.pid = span.span_id
ORDER BY span.wall DESC LIMIT @ROWS@;
""" + _SCOPED + """
SELECT 'TOOL' AS section,
       if(parent_span_id IN (SELECT span_id FROM sub), '하위', '메인') AS scope,
       replaceOne(name, 'Tool: ', '') AS tool_name, count(),
       round(sum(dateDiff('millisecond', start_time, end_time)) / 1000, 1),
       round(max(dateDiff('millisecond', start_time, end_time)) / 1000, 1)
FROM scoped WHERE type = 'TOOL' GROUP BY scope, tool_name ORDER BY 5 DESC LIMIT @ROWS@;
""" + _SCOPED + """
SELECT 'GEN' AS section,
       if(parent_span_id IN (SELECT span_id FROM sub), '하위', '메인') AS scope,
       count(), round(sum(dateDiff('millisecond', start_time, end_time)) / 1000, 1),
       sum(usage_details['output']), sum(usage_details['cache_read_input_tokens'])
FROM scoped WHERE type = 'GENERATION' GROUP BY scope ORDER BY scope LIMIT @ROWS@;
""").replace("@ROWS@", str(_ROW_LIMIT))


class LangfuseTraceReader:
    """Runs one query per report and parses its TSV rows.

    Enabled is a constructor flag rather than a caller check so a deployment
    with no Langfuse never shells out at all.
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        command: Sequence[str] = DEFAULT_QUERY_COMMAND,
        timeout_sec: float = 10.0,
        ingest_wait_sec: float = 0.0,
    ) -> None:
        self._enabled = enabled
        self._ingest_wait_sec = ingest_wait_sec
        self._command = tuple(command)
        self._timeout_sec = timeout_sec

    def read(
        self, session_id: str, since_ts: float, until_ts: float,
    ) -> LangfuseTrace | None:
        return self.lookup(session_id, since_ts, until_ts).trace

    def lookup(self, session_id: str, since_ts: float, until_ts: float) -> TraceLookup:
        if not self._enabled:
            return TraceLookup(None, "랭퓨즈 조회가 꺼져 있습니다(langfuse_trace_enabled 가 거짓)")
        if not session_id:
            return TraceLookup(None, "세션 id 가 없어 랭퓨즈를 조회하지 못했습니다")
        found = self._lookup_once(session_id, since_ts, until_ts)
        waited = 0.0
        while found.empty and waited < self._ingest_wait_sec:
            _pause(INGEST_POLL_SEC)
            waited += INGEST_POLL_SEC
            found = self._lookup_once(session_id, since_ts, until_ts)
        if found.empty:
            log.info("랭퓨즈에 이 세션 구간의 기록이 없다 %s", session_id[:8])
        return found

    def _lookup_once(self, session_id: str, since_ts: float, until_ts: float) -> TraceLookup:
        query = _QUERY
        params = [
            f"--param_session={session_id}",
            f"--param_since={_as_clickhouse_time(since_ts - _CLOCK_SKEW_MARGIN_SEC)}",
            f"--param_until={_as_clickhouse_time(until_ts + _CLOCK_SKEW_MARGIN_SEC)}",
            f"--max_execution_time={_server_timeout_sec(self._timeout_sec)}",
            f"--max_memory_usage={_MAX_MEMORY_BYTES}",
        ]
        try:
            done = subprocess.run(
                [*self._command[:-1], *params, self._command[-1], query],
                capture_output=True, text=True, timeout=self._timeout_sec, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            # The exception text carries the whole argv; log only its type.
            log.warning(
                "랭퓨즈 트레이스 조회에 실패했다 %s : %s (제한 %.1f초)",
                session_id[:8], type(exc).__name__, self._timeout_sec,
            )
            return TraceLookup(None, f"랭퓨즈 조회 명령을 실행하지 못했습니다({type(exc).__name__})")
        if done.returncode != 0:
            log.warning(
                "랭퓨즈 트레이스 조회가 %d 로 끝났다 %s : %s",
                done.returncode, session_id[:8], _safe_stderr(done.stderr or ""),
            )
            return TraceLookup(None, f"랭퓨즈 조회 명령이 종료 코드 {done.returncode} 로 끝났습니다")
        trace = self._parse(done.stdout)
        if trace is None:
            return TraceLookup(None, _NO_ROWS_NOTE)
        return TraceLookup(trace)

    @classmethod
    def from_settings(cls, settings: RuntimeSettings) -> LangfuseTraceReader:
        return cls(
            enabled=settings.langfuse_trace_enabled,
            command=settings.langfuse_query_command or DEFAULT_QUERY_COMMAND,
            timeout_sec=settings.langfuse_query_timeout_sec,
            ingest_wait_sec=INGEST_WAIT_SEC,
        )

    @staticmethod
    def _parse(stdout: str) -> LangfuseTrace | None:
        subagents: list[SubagentSpan] = []
        tools: list[ToolTotal] = []
        generations: list[GenerationTotal] = []
        skipped = 0
        for line in stdout.splitlines():
            cells = line.split("\t")
            section = cells[0] if cells else ""
            try:
                if section == "SUB" and len(cells) >= 9:
                    subagents.append(SubagentSpan(
                        name=cells[1], wall_sec=_finite(cells[2]), llm_calls=int(cells[3]),
                        llm_sec=_finite(cells[4]), output_tokens=int(cells[5]),
                        cache_read_tokens=int(cells[6]), tool_calls=int(cells[7]),
                        tool_sec=_finite(cells[8]),
                    ))
                elif section == "TOOL" and len(cells) >= 6:
                    tools.append(ToolTotal(
                        scope=cells[1], name=cells[2], calls=int(cells[3]),
                        total_sec=_finite(cells[4]), max_sec=_finite(cells[5]),
                    ))
                elif section == "GEN" and len(cells) >= 6:
                    generations.append(GenerationTotal(
                        scope=cells[1], calls=int(cells[2]), total_sec=_finite(cells[3]),
                        output_tokens=int(cells[4]), cache_read_tokens=int(cells[5]),
                    ))
                elif section in _SECTION_MIN_CELLS:
                    skipped += 1
            except ValueError:
                # One unparseable row shouldn't drop the rest of the report.
                skipped += 1
        if skipped:
            log.warning("랭퓨즈 결과에서 읽지 못해 건너뛴 행이 %d 개 있다", skipped)
        if not (subagents or tools or generations):
            return None
        return LangfuseTrace(
            subagents=tuple(subagents), tools=tuple(tools), generations=tuple(generations),
        )


_SECTION_MIN_CELLS = {"SUB": 9, "TOOL": 6, "GEN": 6}


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _finite(cell: str) -> float:
    """float() that rejects nan and inf, which would print into the report."""
    value = float(cell)
    if not math.isfinite(value):
        raise ValueError(cell)
    return value


def _as_clickhouse_time(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


__all__ = [
    "DEFAULT_QUERY_COMMAND",
    "GenerationTotal",
    "LangfuseTrace",
    "LangfuseTraceReader",
    "SubagentSpan",
    "ToolTotal",
    "TraceLookup",
]
