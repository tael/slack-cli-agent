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
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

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
    """"메인" for the main thread, "하위" for inside a subagent."""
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


#: Repeated at the head of each statement: a WITH clause is scoped to its own
#: statement, so the three cannot share one.
_SCOPED = """
WITH scoped AS (
    SELECT * FROM events_core
    WHERE session_id = {session:String} AND is_deleted = 0
      AND start_time BETWEEN {since:DateTime64(3)} AND {until:DateTime64(3)}
),
sub AS (SELECT span_id, name FROM scoped WHERE type = 'SPAN' AND name LIKE 'Subagent:%')
"""

_QUERY = _SCOPED + """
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
ORDER BY span.wall DESC;
""" + _SCOPED + """
SELECT 'TOOL' AS section,
       if(parent_span_id IN (SELECT span_id FROM sub), '하위', '메인') AS scope,
       replaceOne(name, 'Tool: ', '') AS tool_name, count(),
       round(sum(dateDiff('millisecond', start_time, end_time)) / 1000, 1),
       round(max(dateDiff('millisecond', start_time, end_time)) / 1000, 1)
FROM scoped WHERE type = 'TOOL' GROUP BY scope, tool_name ORDER BY 5 DESC;
""" + _SCOPED + """
SELECT 'GEN' AS section,
       if(parent_span_id IN (SELECT span_id FROM sub), '하위', '메인') AS scope,
       count(), round(sum(dateDiff('millisecond', start_time, end_time)) / 1000, 1),
       sum(usage_details['output']), sum(usage_details['cache_read_input_tokens'])
FROM scoped WHERE type = 'GENERATION' GROUP BY scope ORDER BY scope;
"""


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
    ) -> None:
        self._enabled = enabled
        self._command = tuple(command)
        self._timeout_sec = timeout_sec

    def read(
        self, session_id: str, since_ts: float, until_ts: float,
    ) -> LangfuseTrace | None:
        if not self._enabled or not session_id:
            return None
        # A margin on both ends: the hook stamps an event from the engine's
        # own clock, which drifts from the request's start and end by fractions
        # of a second, and a cut exactly at the boundary drops the first call.
        query = _QUERY
        params = [
            f"--param_session={session_id}",
            f"--param_since={_as_clickhouse_time(since_ts - 2)}",
            f"--param_until={_as_clickhouse_time(until_ts + 2)}",
        ]
        try:
            done = subprocess.run(
                [*self._command[:-1], *params, self._command[-1], query],
                capture_output=True, text=True, timeout=self._timeout_sec, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("랭퓨즈 트레이스 조회에 실패했다 %s : %s", session_id[:8], exc)
            return None
        if done.returncode != 0:
            log.warning(
                "랭퓨즈 트레이스 조회가 %d 로 끝났다 %s : %s",
                done.returncode, session_id[:8], (done.stderr or "").strip()[:200],
            )
            return None
        trace = self._parse(done.stdout)
        if trace is None:
            log.info("랭퓨즈에 이 세션 구간의 기록이 없다 %s", session_id[:8])
        return trace

    @staticmethod
    def _parse(stdout: str) -> LangfuseTrace | None:
        subagents: list[SubagentSpan] = []
        tools: list[ToolTotal] = []
        generations: list[GenerationTotal] = []
        for line in stdout.splitlines():
            cells = line.split("\t")
            section = cells[0] if cells else ""
            try:
                if section == "SUB" and len(cells) >= 9:
                    subagents.append(SubagentSpan(
                        name=cells[1], wall_sec=float(cells[2]), llm_calls=int(cells[3]),
                        llm_sec=float(cells[4]), output_tokens=int(cells[5]),
                        cache_read_tokens=int(cells[6]), tool_calls=int(cells[7]),
                        tool_sec=float(cells[8]),
                    ))
                elif section == "TOOL" and len(cells) >= 6:
                    tools.append(ToolTotal(
                        scope=cells[1], name=cells[2], calls=int(cells[3]),
                        total_sec=float(cells[4]), max_sec=float(cells[5]),
                    ))
                elif section == "GEN" and len(cells) >= 6:
                    generations.append(GenerationTotal(
                        scope=cells[1], calls=int(cells[2]), total_sec=float(cells[3]),
                        output_tokens=int(cells[4]), cache_read_tokens=int(cells[5]),
                    ))
            except ValueError:
                # One unparseable row shouldn't drop the rest of the report.
                continue
        if not (subagents or tools or generations):
            return None
        return LangfuseTrace(
            subagents=tuple(subagents), tools=tuple(tools), generations=tuple(generations),
        )


def _as_clickhouse_time(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


__all__ = [
    "DEFAULT_QUERY_COMMAND",
    "GenerationTotal",
    "LangfuseTrace",
    "LangfuseTraceReader",
    "SubagentSpan",
    "ToolTotal",
]
