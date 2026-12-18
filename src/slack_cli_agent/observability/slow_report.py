"""Time breakdown for slow requests and reporting to the troubleshooting channel."""

from __future__ import annotations

import itertools
import json
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from ..config.settings import RuntimeSettings
from ..core.timezones import KST
from ..engine.base import Usage
from ..engine.transcript import SessionTranscriptReader, TranscriptEvent
from ..engine.transcript import _read_timestamped_lines as _timestamped_lines
from ..render.table import as_table
from ..slack.text import clean_excerpt
from .langfuse_trace import LangfuseTrace, LangfuseTraceReader
from .stream_breakdown import StreamBreakdown, StreamBreakdownCalculator
from .worker_report import format_trace_note, format_workers
from .worker_usage import ToolCapLookup, WorkerRun, read_worker_runs_of

#: Maps the name of the engine that answered to the reader for its transcript
#: format. Empty name means the profile's primary engine.
TranscriptReaderResolver = Callable[[str], SessionTranscriptReader]

log = logging.getLogger(__name__)

#: The engine's reply when Agent names a subagent the turn was not given.
_MISSING_AGENT_RE = re.compile(r"Agent type '([\w-]+)' not found")


@dataclass(frozen=True)
class TurnSignals:
    """Causes the time split cannot show: a delegation to an unregistered
    worker, and finish-review blocks that made the answer be rewritten."""

    missing_agents: tuple[str, ...] = ()
    stop_blocks: int = 0
    workers: tuple[WorkerRun, ...] = ()
    trace_note: str = ""
    """Why the Langfuse trace is absent, empty when it was read."""


def read_turn_signals(
    reader: SessionTranscriptReader, session_id: str, since_ts: float | None, until_ts: float | None,
) -> TurnSignals:
    """TurnSignals of one request window; empty parts where the format has none."""
    def inside(ts: float) -> bool:
        return (since_ts is None or ts >= since_ts) and (until_ts is None or ts <= until_ts)

    stop_blocks = sum(
        1 for event in reader.read_timing(session_id, since_ts=since_ts)
        if event.kind == "stop_block" and inside(event.ts)
    )
    missing: list[str] = []
    path_of = getattr(reader, "transcript_path", None) or getattr(reader, "find_transcript_path", None)
    path = path_of(session_id) if callable(path_of) else None
    if path is not None and Path(path).exists():
        for ts, data in _timestamped_lines(Path(path)):
            if not inside(ts):
                continue
            for name in _MISSING_AGENT_RE.findall(json.dumps(data, ensure_ascii=False)):
                if name not in missing:
                    missing.append(name)
    return TurnSignals(missing_agents=tuple(missing), stop_blocks=stop_blocks)


#: Row cap for the Langfuse subagent and tool tables.
_TRACE_TABLE_MAX_ROWS = 10


@dataclass(frozen=True)
class GapDetail:
    duration_sec: float
    start_ts: float
    end_ts: float
    last_tool_brief: str
    output_tokens: int | None
    think_sec: float
    wait_sec: float
    retry_orphan_tokens: int | None = None
    """Tokens left behind by an aborted attempt, if this gap turned out to be a retry."""
    is_tool_wait: bool = False
    """True when the gap is spent waiting for a tool result, not on the model."""


@dataclass(frozen=True)
class TimeBreakdown:
    start_ts: float
    end_ts: float
    tool_sec: float
    think_sec: float
    wait_sec: float
    top_gaps: Sequence[GapDetail] = ()
    retry_sec: float = 0.0
    retries: Mapping[float, int] = field(default_factory=dict)
    """Retry timestamp -> tokens left behind by the aborted attempt. See detect_retries()."""
    splits_tool_time: bool = True
    """False when the transcript has no tool-call/tool-result pair, so tool_sec
    is unknown rather than zero. Comes from the reader, not the events."""
    reports_output_tokens: bool = True
    """False when the transcript has no per-turn output tokens, so think_sec is
    unknown and wait_sec absorbs it. Also from the reader."""
    reports_cache_usage: bool = True
    """False when the transcript has no per-request cache numbers, so retries
    cannot be inferred at all and the verdict column stays empty."""

    @property
    def total_span(self) -> float:
        # A transcript that records whole seconds only shortens the span while
        # leaving the gaps intact, and the shares then read past 100 percent.
        # The parts are what the table shows, so they set the floor.
        parts = self.tool_sec + self.think_sec + self.wait_sec + self.retry_sec
        return max(self.end_ts - self.start_ts, parts, 0.001)  # floor to avoid division by zero


def detect_retries(events: Sequence[TranscriptEvent]) -> dict[float, int]:
    """Infer retried requests from cache usage: a retry reads the cache the aborted
    attempt already wrote, so cache_creation is 0 while cache_read exceeds the prior
    request's read+creation total. There's no direct failure event to key off of, so
    this is reconstructed from usage numbers alone.
    """
    seen: set[str | None] = set()
    reqs: list[tuple[float, int, int]] = []
    for event in events:
        if event.role != "assistant" or event.cache_read_tokens is None or event.request_id in seen:
            continue
        # A request can log the same usage on multiple lines; only the first counts.
        seen.add(event.request_id)
        reqs.append((event.ts, event.cache_creation_tokens or 0, event.cache_read_tokens))

    found: dict[float, int] = {}
    for (_, prev_cache_creation, prev_cache_read), (ts, cache_creation, cache_read) in itertools.pairwise(reqs):
        orphan = cache_read - (prev_cache_read + prev_cache_creation)
        if cache_creation == 0 and orphan > 0:
            found[ts] = orphan
    return found


class TimeBreakdownCalculator:
    """Splits a session's elapsed time into tool execution, thinking, plain wait, and retry.

    A gap right after tool_use ending in tool_result is tool execution. For other
    assistant-turn gaps, output_tokens / assumed_tokens_per_sec estimates the upper
    bound of time explained by token generation (thinking); the remainder is plain
    wait. Gaps with unknown token counts are all plain wait — this is an estimate,
    not an exact split. Wait time inside a gap detect_retries() flags as a retry is
    booked separately, since it's neither thinking nor network latency but time lost
    re-issuing an aborted request.
    """

    def __init__(self, assumed_tokens_per_sec: float, top_n: int = 3) -> None:
        self._assumed_tokens_per_sec = assumed_tokens_per_sec
        self._top_n = top_n

    def compute(
        self, reader: SessionTranscriptReader, session_id: str, since_ts: float | None = None,
    ) -> TimeBreakdown | None:
        # The reader is an argument, not constructor state: which engine answered
        # (and therefore which transcript format to read) is decided per request,
        # and a fallback answer comes from a different engine than the primary.
        try:
            events = reader.read(session_id)
        except Exception as exc:  # noqa: BLE001 — a calc failure must not break request handling
            log.warning("시간 분해용 세션 기록을 읽지 못했다 %s : %s", session_id[:8], exc)
            return None

        if since_ts is not None:
            # Session files accumulate events across requests; drop everything before this request started.
            events = [event for event in events if event.ts >= since_ts]
        if len(events) < 2:
            return None

        start_ts, end_ts = events[0].ts, events[-1].ts
        retries = detect_retries(events)
        tool_sec = 0.0
        think_sec = 0.0
        wait_sec = 0.0
        retry_sec = 0.0
        gaps: list[GapDetail] = []

        prev = events[0]
        last_tool_brief = prev.brief if prev.kind == "tool_use" else ""
        for event in events[1:]:
            duration = max(0.0, event.ts - prev.ts)
            # Parallel calls return one result line each. Only the first follows
            # a tool_use; the wait until each later result is still tool time,
            # and dropping it once hid a 665-second subagent wait entirely.
            is_tool_result_for_prev_call = (
                prev.kind in ("tool_use", "tool_result")
                and event.role == "user" and event.kind == "tool_result"
            )
            if is_tool_result_for_prev_call:
                tool_sec += duration
                # Without a row here a long subagent wait never reached the
                # gap table, and the table pointed at short model turns instead.
                gaps.append(GapDetail(
                    duration_sec=duration, start_ts=prev.ts, end_ts=event.ts,
                    last_tool_brief=last_tool_brief, output_tokens=None,
                    think_sec=0.0, wait_sec=0.0, is_tool_wait=True,
                ))
            elif event.role == "assistant":
                if event.output_tokens:
                    think = min(duration, event.output_tokens / self._assumed_tokens_per_sec)
                else:
                    think = 0.0
                wait = duration - think
                think_sec += think
                orphan_tokens = retries.get(event.ts)
                if orphan_tokens:
                    retry_sec += wait
                else:
                    wait_sec += wait
                gaps.append(GapDetail(
                    duration_sec=duration, start_ts=prev.ts, end_ts=event.ts,
                    last_tool_brief=last_tool_brief, output_tokens=event.output_tokens,
                    think_sec=think, wait_sec=wait, retry_orphan_tokens=orphan_tokens,
                ))
            if event.kind == "tool_use":
                last_tool_brief = event.brief
            prev = event

        gaps.sort(key=lambda gap: -gap.duration_sec)
        return TimeBreakdown(
            start_ts=start_ts, end_ts=end_ts, tool_sec=tool_sec,
            think_sec=think_sec, wait_sec=wait_sec, top_gaps=tuple(gaps[: self._top_n]),
            retry_sec=retry_sec, retries=retries,
            splits_tool_time=reader.splits_tool_time,
            reports_output_tokens=reader.reports_output_tokens,
            reports_cache_usage=reader.reports_cache_usage,
        )


@dataclass(frozen=True)
class ElapsedDiagnosis:
    diagnosis: str
    elapsed_desc: str


class ElapsedDiagnostician:
    """Detects sleep/disconnect gaps from the difference between wall-clock and monotonic elapsed time."""

    def __init__(self, sleep_gap_suspect_sec: float) -> None:
        self._sleep_gap_suspect_sec = sleep_gap_suspect_sec

    def diagnose(self, elapsed: float, mono_elapsed: float | None) -> ElapsedDiagnosis:
        if mono_elapsed is None:
            return ElapsedDiagnosis(
                diagnosis="판단 불가, 소요 기록에 작업시간 값이 없습니다",
                elapsed_desc=f"{elapsed:.0f}초",
            )
        gap = max(0.0, elapsed - mono_elapsed)
        if gap >= self._sleep_gap_suspect_sec:
            return ElapsedDiagnosis(
                diagnosis=(
                    f"공백 의심, 노트북 잠자기 또는 연결 끊김으로 시계만 돈 구간이 약 {gap:.0f}초 "
                    "섞여 있습니다. 처리 지연이 아닐 가능성이 높습니다"
                ),
                elapsed_desc=f"{elapsed:.0f}초, 실제 작업 {mono_elapsed:.0f}초 + 공백 {gap:.0f}초",
            )
        return ElapsedDiagnosis(diagnosis="실제 처리에 시간이 걸렸습니다", elapsed_desc=f"{elapsed:.0f}초")


@dataclass(frozen=True)
class SlowRequestMeta:
    """Everything the slow-request report is allowed to carry.

    This goes to the troubleshooting channel, which is not the channel the
    request came from, so nothing here may hold engine output or file contents:
    stdout carries the engine's reply body, which can quote the originating
    conversation, a file it read, or a linked thread. Keeping raw out
    of the type rather than filtering at the formatter means a field added later
    can't leak by default.
    """

    elapsed_wall: float
    mono_elapsed: float | None
    started: float | None  # this request's start (since_ts); falls back to the whole session if unset
    model: str
    model_actual: str | None
    effort: str
    num_turns: int | None
    reason: str | None  # e.g. "timeout"
    session_id: str
    resume: bool
    channel: str
    channel_name: str
    text: str
    usage: Usage | None = None
    #: Engine that actually answered. Empty means the profile's primary.
    engine: str = ""


def _fmt_tokens(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.0f}k"
    return str(count)


#: Display order and label for each counted usage field.
_USAGE_LABELS = (
    ("input_tokens", "입력"),
    ("cache_creation_tokens", "캐시 기록"),
    ("cache_read_tokens", "캐시 읽기"),
    ("output_tokens", "출력"),
)


@dataclass(frozen=True)
class SessionContext:
    """Current context usage and limit for a session. Either can be None: `used` when the
    session has no usage recorded yet, `limit` when the model isn't in the context-limit table.
    """

    used: int | None
    limit: int | None


class SessionContextCalculator:
    """Estimates context usage from the last assistant turn's usage — input + cache
    creation + cache read + output is the size the next turn inherits.
    """

    def __init__(self, context_limit: Mapping[str, int]) -> None:
        self._context_limit = context_limit

    def compute(
        self, reader: SessionTranscriptReader, session_id: str, model: str | None = None,
    ) -> SessionContext:
        limit = self._context_limit.get(model or "")
        used: int | None = None
        for event in reader.read(session_id):
            if event.role != "assistant":
                continue
            counts = (
                event.input_tokens,
                event.cache_creation_tokens,
                event.cache_read_tokens,
                event.output_tokens,
            )
            # Skip turns with no usage at all; treating them as 0 would report usage
            # as 0 whenever the last turn happens to lack usage.
            if all(count is None for count in counts):
                continue
            used = sum(count or 0 for count in counts)
        return SessionContext(used=used, limit=limit)


class SessionContextPort(Protocol):
    """What UsageRowBuilder needs. SessionContextCalculator satisfies it."""

    def compute(
        self, reader: SessionTranscriptReader, session_id: str, model: str | None = None,
    ) -> SessionContext: ...


class UsageRowBuilder:
    """Builds token usage rows, but only for owner-only channels — token usage is
    sensitive, so this is enforced in code rather than left to convention.
    """

    def __init__(
        self,
        owner_only_channels: frozenset[str],
        session_context: SessionContextPort | None = None,
    ) -> None:
        self._owner_only_channels = owner_only_channels
        self._session_context = session_context

    def build(
        self,
        usage: Usage | None,
        troubleshoot_channel: str,
        *,
        reader: SessionTranscriptReader | None = None,
        session_id: str = "",
        model: str | None = None,
    ) -> list[tuple[str, str]]:
        if troubleshoot_channel not in self._owner_only_channels:
            return []
        rows = [self._token_row(usage)]
        # Without a calculator or a reader, omit the session row entirely rather
        # than guess at 0.
        if self._session_context is not None and reader is not None:
            rows.append(self._session_row(reader, session_id, model))
        return rows

    def _token_row(self, usage: Usage | None) -> tuple[str, str]:
        if usage is None:
            return ("토큰", "기록 없음, 실패로 끝나 사용량이 남지 않았습니다")
        # An engine that doesn't report a field at all (e.g. Gemini's cache
        # creation) marks it unavailable; a printed 0 would read as a real
        # zero, and so would adding it to the total.
        parts = []
        total = 0
        for name, label in _USAGE_LABELS:
            if name in usage.unavailable:
                parts.append(f"{label} 판정 불가")
                continue
            value = int(getattr(usage, name))
            total += value
            parts.append(f"{label} {_fmt_tokens(value)}")
        detail = " / ".join(parts)
        if usage.unavailable:
            return ("토큰", f"{total:,}개 이상 ({detail})")
        return ("토큰", f"{total:,}개 ({detail})")

    def _session_row(
        self, reader: SessionTranscriptReader, session_id: str, model: str | None,
    ) -> tuple[str, str]:
        assert self._session_context is not None
        context = self._session_context.compute(reader, session_id, model)
        if context.used is None:
            return ("세션", "조회 실패, 세션 기록에 사용량이 없습니다")
        if context.limit:
            ratio = 100 * context.used / context.limit
            return ("세션", f"{_fmt_tokens(context.used)}/{_fmt_tokens(context.limit)} ({ratio:.0f}퍼센트)")
        # Without a known limit, don't compute a ratio — a guessed limit would misjudge how close to exhaustion.
        return ("세션", (
            f"{_fmt_tokens(context.used)} 사용, 한도 미상 "
            f"({model or '?'} 의 맥락 한도를 확인하지 못했습니다)"
        ))


class SlowReportFormatter:
    def __init__(self, assumed_tokens_per_sec: float, now: Callable[[], float] = time.time) -> None:
        self._assumed_tokens_per_sec = assumed_tokens_per_sec
        self._now = now

    def format(
        self,
        meta: SlowRequestMeta,
        diagnosis: ElapsedDiagnosis,
        breakdown: TimeBreakdown | None,
        usage_rows: Sequence[tuple[str, str]] = (),
        measured: StreamBreakdown | None = None,
        trace: LangfuseTrace | None = None,
        signals: TurnSignals | None = None,
    ) -> tuple[str, str]:
        rows: list[tuple[str, str]] = [
            ("발생", self._occurred_at(meta)),
            ("대화", meta.channel_name),
            ("진단", diagnosis.diagnosis),
            ("소요", diagnosis.elapsed_desc + (" (상한에 걸려 중단)" if meta.reason == "timeout" else "")),
            *usage_rows,
            ("모델 / effort", self._model_effort_cell(meta)),
            ("세션 이어감", "예" if meta.resume else "아니오 (새 대화)"),
        ]
        if meta.num_turns:
            rows.append(("모델 턴 수", str(meta.num_turns)))
        # Unescape before truncating, or the cap applies to the raw text and
        # the excerpt comes out shorter than it should.
        rows.append(("요청", (clean_excerpt(meta.text) or "")[:200]))

        summary = "*느린 요청 트러블슈팅*\n\n" + as_table(rows) + "\n\n시간 분해와 원인은 이 스레드에 이어 답니다."

        detail = self._format_detail(meta, breakdown, show_assumed=measured is None, signals=signals)
        # The per-worker table stands in for the trace's subagent table when the trace is absent.
        workers = signals.workers if signals is not None else ()
        trace_note = signals.trace_note if signals is not None else ""
        hand_back = format_workers(workers) if trace is None or not trace.subagents else ""
        extra = "\n\n".join(
            part for part in (
                self._format_measured(measured), self._format_trace(trace), hand_back, format_trace_note(trace_note),
            ) if part
        )
        return summary, (detail + "\n\n" + extra if extra else detail)

    def _format_measured(self, measured: StreamBreakdown | None) -> str:
        """The four stream shares. Separate from _format_detail so a transcript
        without stream durations keeps the estimate-only report it had.
        """
        if measured is None:
            return ""
        total = measured.total_sec or 0.001

        def row(label: str, seconds: float) -> tuple[str, str, str]:
            return (label, f"{seconds:.1f}초", f"{100 * seconds / total:.1f}퍼센트")

        rows = [
            row("도구 인자 스트리밍", measured.tool_input_sec),
            row("사고 스트리밍", measured.thinking_sec),
        ]
        if measured.residual_split:
            rows += [
                row("캐시 읽기·프리필", measured.prefill_sec),
                row("본문 생성", measured.body_sec),
            ]
        else:
            rows.append(row("본문+프리필(미분리)", measured.unsplit_sec))
        lines = [
            "*실측 분해*",
            "",
            f"- 대상 : 모델 호출 {len(measured.calls)}회, 합계 {total:.1f}초",
            "- 사고와 도구 인자는 기록에 남은 스트리밍 실측입니다. 토큰 수로 나눈 근사치가 아닙니다",
        ]
        if measured.thinking_rate:
            lines.append(
                f"- 사고 토큰 {measured.thinking_tokens:,}개를 초당 {measured.thinking_rate:.1f}개로 냈습니다 "
                "(스트리밍 실측이 있는 호출만 센 값)"
            )
        correlation = measured.cache_read_correlation
        if correlation is not None:
            if measured.residual_split:
                lines.append(f"- 캐시 읽기량과 잔여시간의 상관계수 {correlation:+.2f}")
            else:
                lines.append(
                    f"- 캐시 읽기량과 잔여시간의 상관계수가 {correlation:+.2f}로 낮아 "
                    "캐시 읽기 환산으로 본문과 프리필을 가르지 않았습니다"
                )
        if measured.residual_split and measured.cache_read_rate:
            lines.append(
                f"- 캐시 읽기 {measured.cache_read_tokens:,}개가 초당 {measured.cache_read_rate:,.0f}개로 "
                "처리된 것으로 환산해 프리필 몫을 갈랐습니다"
            )
        if measured.scaled_calls:
            lines.append(f"- 벽시계 초과로 축소한 호출 {measured.scaled_calls}회")
        if measured.unmeasured_calls:
            lines.append(f"- 스트리밍 실측 없는 호출 {measured.unmeasured_calls}회")
        lines += ["", as_table(rows, head=("구분", "합계", "비중"))]

        kinds = measured.by_kind()
        if kinds:
            lines += [
                "",
                "*호출 유형별*",
                "",
                as_table(
                    [
                        (
                            kind.label, str(kind.calls), f"{kind.wall_sec:.1f}초",
                            f"{kind.thinking_sec:.1f}초", f"{kind.tool_input_sec:.1f}초",
                            f"{kind.residual_sec:.1f}초",
                        )
                        for kind in kinds
                    ],
                    head=("낸 것", "호출", "소요", "사고", "인자", "잔여"),
                ),
            ]
        return "\n".join(lines)

    @staticmethod
    def _capped(rows: list[tuple[str, ...]], columns: int) -> list[tuple[str, ...]]:
        """At most _TRACE_TABLE_MAX_ROWS rows, then one row counting the rest."""
        if len(rows) <= _TRACE_TABLE_MAX_ROWS:
            return rows
        hidden = len(rows) - _TRACE_TABLE_MAX_ROWS
        filler = ("",) * (columns - 1)
        return [*rows[:_TRACE_TABLE_MAX_ROWS], (f"외 {hidden}건", *filler)]

    @classmethod
    def _format_trace(cls, trace: LangfuseTrace | None) -> str:
        """Subagent and tool timings the transcript's main thread cannot show."""
        if trace is None:
            return ""
        lines: list[str] = []
        if trace.subagents:
            lines += [
                "*하위 작업자*",
                "",
                as_table(
                    cls._capped([
                        (
                            span.name.replace("Subagent: ", ""), f"{span.wall_sec:.1f}초",
                            str(span.llm_calls), f"{span.llm_sec:.1f}초", f"{span.output_tokens:,}",
                            f"{span.tool_calls}회 / {span.tool_sec:.1f}초",
                        )
                        for span in trace.subagents
                    ], 6),
                    head=("작업", "벽시계", "LLM 호출", "LLM 시간", "출력 토큰", "도구"),
                ),
                "",
                (
                    f"겹쳐 돌아 벽시계로는 {trace.subagent_wall_sec:.1f}초에 끝났습니다. "
                    f"직렬이면 {trace.subagent_llm_sec:.1f}초였을 작업이고, "
                    f"출력 토큰 {trace.subagent_output_tokens:,}개는 위 분해에 들어가지 않습니다."
                ),
            ]
        if trace.tools:
            if lines:
                lines.append("")
            lines += [
                "*도구 실행 시간*",
                "",
                as_table(
                    cls._capped([
                        (tool.scope, tool.name, f"{tool.calls}회", f"{tool.total_sec:.1f}초", f"{tool.max_sec:.1f}초")
                        for tool in trace.tools
                    ], 5),
                    head=("위치", "도구", "호출", "합계", "최장"),
                ),
            ]
        if trace.generations:
            if lines:
                lines.append("")
            lines += [
                "*LLM 호출 위치별*",
                "",
                as_table(
                    [
                        (
                            gen.scope, f"{gen.calls}회", f"{gen.total_sec:.1f}초",
                            f"{gen.output_tokens:,}", f"{gen.cache_read_tokens:,}",
                        )
                        for gen in trace.generations
                    ],
                    head=("위치", "호출", "소요", "출력 토큰", "캐시 읽기"),
                ),
            ]
        return "\n".join(lines)

    def _occurred_at(self, meta: SlowRequestMeta) -> str:
        # Prefer the request's actual start time; the report time is offset later by the elapsed duration.
        ts = meta.started if meta.started is not None else self._now()
        return datetime.fromtimestamp(ts, KST).strftime("%H:%M:%S") + " KST"

    def _format_detail(
        self, meta: SlowRequestMeta, breakdown: TimeBreakdown | None, *, show_assumed: bool = True,
        signals: TurnSignals | None = None,
    ) -> str:
        if breakdown is None:
            return "*시간 분해*\n\n계산하지 못했습니다. 세션 기록이 없습니다."

        total_span = breakdown.total_span
        tool_pct = 100 * breakdown.tool_sec / total_span
        think_pct = 100 * breakdown.think_sec / total_span
        wait_pct = 100 * breakdown.wait_sec / total_span
        retry_pct = 100 * breakdown.retry_sec / total_span
        scope = "이번 요청" if meta.started is not None else "세션 전체, 이번 요청 경계 미상"

        rows = []
        if breakdown.splits_tool_time:
            rows.append(("도구 실행", f"{breakdown.tool_sec:.1f}초", f"{tool_pct:.1f}퍼센트"))
        if breakdown.reports_output_tokens:
            rows += [
                ("출력 토큰으로 설명되는 시간", f"{breakdown.think_sec:.1f}초", f"{think_pct:.1f}퍼센트"),
                ("출력 토큰으로 설명 안 되는 시간", f"{breakdown.wait_sec:.1f}초", f"{wait_pct:.1f}퍼센트"),
            ]
        else:
            model_sec = breakdown.think_sec + breakdown.wait_sec
            rows.append(("엔진 처리(미분리)", f"{model_sec:.1f}초", f"{100 * model_sec / total_span:.1f}퍼센트"))
        rows.append(("재시도로 버린 시간", f"{breakdown.retry_sec:.1f}초", f"{retry_pct:.1f}퍼센트"))

        lines = [
            "*시간 분해*",
            "",
            (
                f"- 대상 : {scope}, 세션 {meta.session_id[:8]} "
                f"{total_span:.1f}초 ({breakdown.start_ts:.0f}부터 {breakdown.end_ts:.0f}까지)"
            ),
        ]
        if breakdown.reports_output_tokens:
            if show_assumed:
                lines.append(
                    f"- 위 두 줄은 출력 토큰 수를 초당 {self._assumed_tokens_per_sec:.0f}개로 나눠 "
                    "가른 근사치입니다. 실측이 아닙니다"
                )
        else:
            lines.append(
                "- 이 엔진의 기록은 턴별 출력 토큰을 남기지 않아, 사고와 대기를 나누지 않았습니다"
            )
        if not breakdown.splits_tool_time:
            lines.append(
                "- 이 엔진의 기록은 도구 호출과 결과가 한 단계라, 도구 실행과 대기를 가를 수 없습니다"
            )
        lines += ["", as_table(rows, head=("구분", "합계", "비중"))]

        if breakdown.top_gaps:
            lines += [
                "",
                "*긴 구간*",
                "",
                as_table(self._gap_rows(breakdown), head=self._gap_head(breakdown)),
                "",
                (
                    "기록에 남은 단계 사이의 긴 구간입니다. 토큰으로 설명되는 시간도 이 안에 들어 있습니다."
                    if breakdown.reports_output_tokens
                    else "기록에 남은 단계 사이의 긴 구간입니다. 무엇에 쓴 시간인지는 이 기록으로 알 수 없습니다."
                ),
            ]

        if breakdown.retries:
            lines += [
                "",
                "*끊겼다 다시 부른 요청*",
                "",
                as_table(
                    [(f"{ts:.0f}", f"{orphan:,}") for ts, orphan in sorted(breakdown.retries.items())],
                    head=("다시 부른 시각(epoch)", "끊긴 시도가 남긴 토큰"),
                ),
                "",
                "캐시 사용량으로 역산한 판정입니다. 실패 이벤트 자체는 기록에 남지 않습니다.",
            ]

        lines += ["", "*원인*", ""]
        # Lead with retry time when present — attributing it to thinking/wait instead
        # would wrongly suggest lowering effort as the fix.
        if retry_pct > 30:
            head = "시간 대부분이 끊겼다 다시 부르느라 버린 시간입니다. " if retry_pct > 50 else ""
            lines.append(
                f"- {head}끊겼다 다시 부르느라 버린 시간이 {breakdown.retry_sec:.1f}초, "
                f"전체의 {retry_pct:.0f}퍼센트입니다. 캐시 사용량으로 역산한 값입니다."
            )
        elif not breakdown.reports_output_tokens and think_pct + wait_pct > 50:
            # Without the share check, "mostly" would go out even when tools
            # took the bulk of the time.
            model_pct = think_pct + wait_pct
            lines.append(
                f"- 시간 대부분이 엔진 처리 구간입니다. "
                f"{breakdown.think_sec + breakdown.wait_sec:.1f}초, 전체의 {model_pct:.0f}퍼센트입니다. "
                "토큰 기록이 없어 사고와 대기 중 무엇인지는 이 기록으로 알 수 없습니다."
            )
        elif not breakdown.reports_output_tokens and tool_pct > 30:
            lines.append(
                f"- 도구 실행 자체가 {breakdown.tool_sec:.1f}초, 전체의 {tool_pct:.0f}퍼센트를 차지합니다."
            )
        elif not breakdown.reports_output_tokens:
            lines.append("- 토큰 기록이 없어 어느 구간에 시간이 몰렸는지 세분화할 수 없습니다.")
        elif wait_pct > 50:
            lines.append(
                f"- 시간 대부분이 출력 토큰으로 설명되지 않는 구간입니다. {breakdown.wait_sec:.1f}초, "
                f"전체의 {wait_pct:.0f}퍼센트입니다."
            )
        elif think_pct > 50:
            lines.append(
                f"- 시간 대부분이 출력 토큰 생성으로 설명되는 구간입니다. {breakdown.think_sec:.1f}초, "
                f"전체의 {think_pct:.0f}퍼센트입니다."
            )
        elif tool_pct > 30:
            lines.append(
                f"- 도구 실행 자체가 {breakdown.tool_sec:.1f}초, 전체의 {tool_pct:.0f}퍼센트를 차지합니다."
            )
        else:
            lines.append("- 특정 구간에 시간이 몰리지 않고 고르게 분산돼 있습니다.")

        remedies = [
            *self._signal_remedies(signals),
            *self._remedies(breakdown, tool_pct, think_pct, wait_pct, retry_pct),
        ]
        lines += ["", "*개선 방안*", "", *remedies]
        return "\n".join(lines)

    @staticmethod
    def _signal_remedies(signals: TurnSignals | None) -> list[str]:
        """Remedies for causes found in the transcript itself; they lead
        because they name what went wrong, not only where time went."""
        if signals is None:
            return []
        lines: list[str] = []
        if signals.missing_agents:
            names = ", ".join(signals.missing_agents)
            lines.append(
                f"- 등록되지 않은 작업자 {names} 를 불러 위임이 실패했습니다. 지침과 플래너가 안내하는 "
                "작업자를 프로필 agents 에 등록하거나, 등록된 작업자만 안내하도록 맞춥니다."
            )
        if signals.stop_blocks:
            lines.append(
                f"- 마감 검수가 답을 {signals.stop_blocks}회 막아 답을 다시 썼습니다. 첫 답에서 미루기 표현과 "
                "이번 턴에 조회하지 않은 단정을 빼면 재작성 시간이 줄어듭니다."
            )
        return lines

    @staticmethod
    def _remedies(
        breakdown: TimeBreakdown, tool_pct: float, think_pct: float, wait_pct: float, retry_pct: float,
    ) -> list[str]:
        """Turns the dominant share into the change that would shorten it.

        Follows the same priority as the cause lines, so the remedy never
        argues with the cause printed right above it.
        """
        tool_gaps = [gap for gap in breakdown.top_gaps if gap.is_tool_wait]
        longest_tool = max(tool_gaps, key=lambda gap: gap.duration_sec, default=None)
        if retry_pct > 30:
            return [
                "- 끊겼다 다시 부른 시간이 원인이라 effort 나 프롬프트를 바꿔도 줄지 않습니다.",
                "- 같은 시각 다른 요청에도 재시도가 있었는지 대조해 연결 쪽 문제인지 먼저 가릅니다.",
            ]
        if tool_pct > 30 and longest_tool is not None and longest_tool.last_tool_brief.startswith("Agent"):
            return [
                f"- 메인이 작업자 결과를 {longest_tool.duration_sec:.0f}초 기다렸습니다. 이 대기가 가장 큰 몫입니다.",
                (
                    "- 진단과 수정을 한 작업자에 함께 맡기지 않습니다. 진단만 전경으로 받아 답에 쓰고, "
                    "수정과 시험은 백그라운드로 돌린 뒤 WATCH 로 마무리합니다."
                ),
                "- 위임 지시문에 종료 기한을 둡니다. 턴 마감에서 커밋, 푸시, 재기동 몫을 먼저 뺀 시간입니다.",
            ]
        if tool_pct > 30:
            brief = longest_tool.last_tool_brief if longest_tool is not None else "-"
            return [
                f"- 도구 실행이 가장 큰 몫입니다. 가장 긴 대기는 {brief} 입니다.",
                "- 오래 걸리는 명령은 범위를 좁히거나 백그라운드로 돌리고 WATCH 로 마무리합니다.",
            ]
        if breakdown.reports_output_tokens and wait_pct > 50:
            return [
                (
                    "- 출력 토큰으로 설명되지 않는 대기가 큽니다. 같은 시각 다른 요청의 지연과 대조해 "
                    "엔진 쪽 대기인지 먼저 가립니다."
                ),
            ]
        if breakdown.reports_output_tokens and think_pct > 50:
            return [
                (
                    "- 출력 생성 자체가 깁니다. 긴 위임 지시문과 스크립트 인자를 줄이고, "
                    "긴 문서 작성은 작업자에게 넘깁니다."
                ),
            ]
        return [
            "- 한 곳에 몰린 시간이 없습니다. 독립 조회를 한 응답에 묶어 모델 턴 수를 줄이는 것이 남은 방법입니다.",
        ]

    @staticmethod
    def _gap_head(breakdown: TimeBreakdown) -> tuple[str, ...]:
        # Columns derived from output tokens are dropped rather than filled
        # with dashes, which would read as a real zero.
        verdict = ("판정",) if breakdown.reports_cache_usage else ()
        if not breakdown.reports_output_tokens:
            return ("순위", "소요", "직전 도구", *verdict)
        return ("순위", "소요", "직전 도구", "구간 끝 출력 토큰", "사고/대기 근사", *verdict)

    @staticmethod
    def _gap_rows(breakdown: TimeBreakdown) -> list[tuple[str, ...]]:
        rows: list[tuple[str, ...]] = []
        for i, gap in enumerate(breakdown.top_gaps):
            head = (str(i + 1), f"{gap.duration_sec:.1f}초", gap.last_tool_brief or "-")
            verdict = ("재시도" if gap.retry_orphan_tokens else "-",) if breakdown.reports_cache_usage else ()
            if gap.is_tool_wait and breakdown.reports_output_tokens:
                rows.append((*head, "-", "도구 결과 대기", *verdict))
                continue
            if not breakdown.reports_output_tokens:
                rows.append((*head, *verdict))
                continue
            rows.append((
                *head,
                f"{gap.output_tokens:,}" if gap.output_tokens else "-",
                f"사고 {gap.think_sec:.1f}초 / 대기 {gap.wait_sec:.1f}초",
                *verdict,
            ))
        return rows

    @staticmethod
    def _model_effort_cell(meta: SlowRequestMeta) -> str:
        shown = meta.model if not meta.model_actual or meta.model_actual == meta.model else (
            f"{meta.model} (실제 {meta.model_actual})"
        )
        return f"{shown} / {meta.effort or '?'}"


class SlowReportPublisher(Protocol):
    def post(self, channel: str, thread_ts: Any, text: str, rich: bool) -> str | None: ...


class SlowRequestReporter:
    """Opens a new thread in the troubleshooting channel for one slow request.
    Any failure here is swallowed — a reporting failure must not undo an
    already-completed request.
    """

    def __init__(
        self,
        *,
        publisher: SlowReportPublisher,
        calculator: TimeBreakdownCalculator,
        diagnostician: ElapsedDiagnostician,
        formatter: SlowReportFormatter,
        settings: RuntimeSettings,
        troubleshoot_channel: str,
        readers: TranscriptReaderResolver,
        usage_row_builder: UsageRowBuilder | None = None,
        trace_reader: LangfuseTraceReader | None = None,
        tool_cap_of: ToolCapLookup | None = None,
    ) -> None:
        self._tool_cap_of = tool_cap_of
        self._publisher = publisher
        self._calculator = calculator
        self._readers = readers
        self._measured_calculator = StreamBreakdownCalculator()
        self._trace_reader = trace_reader or LangfuseTraceReader()
        self._diagnostician = diagnostician
        self._formatter = formatter
        self._settings = settings
        self._troubleshoot_channel = troubleshoot_channel
        self._usage_row_builder = usage_row_builder or UsageRowBuilder(settings.owner_only_channels)
        # The report carries the request text, the channel name and the session
        # id. Outside an owner-only channel that reaches everyone in it, so the
        # decision is made here at assembly rather than per post -- a config
        # mistake should be visible at startup, not only in what stops arriving.
        self._owner_only = (
            not troubleshoot_channel or troubleshoot_channel in settings.owner_only_channels
        )
        if not self._owner_only:
            log.warning(
                "느린 요청 보고를 끕니다 : 트러블슈팅 채널 %s 이 소유자 전용이 아닙니다. "
                "settings 의 owner_only_channels 에 넣으면 보고가 다시 나갑니다.",
                troubleshoot_channel,
            )

    def maybe_report(self, meta: SlowRequestMeta) -> str | None:
        if meta.elapsed_wall < self._settings.slow_report_sec:
            return None
        if not self._troubleshoot_channel:
            return None
        if not self._owner_only:
            return None

        try:
            return self._report(meta)
        except Exception as exc:  # noqa: BLE001 — a reporting failure must not clobber the request result
            log.error("느린 요청 보고 실패 : %s", exc)
            return None

    def _report(self, meta: SlowRequestMeta) -> str | None:
        diagnosis = self._diagnostician.diagnose(meta.elapsed_wall, meta.mono_elapsed)
        reader = self._readers(meta.engine)
        breakdown = self._calculator.compute(reader, meta.session_id, since_ts=meta.started)
        usage_rows = self._usage_row_builder.build(
            meta.usage, self._troubleshoot_channel,
            reader=reader, session_id=meta.session_id, model=meta.model,
        )
        measured, trace, trace_note = self._measured_parts(reader, meta)
        signals: TurnSignals | None = None
        try:
            until = (meta.started + meta.elapsed_wall) if meta.started is not None else None
            signals = read_turn_signals(reader, meta.session_id, meta.started, until)
        except Exception as exc:  # noqa: BLE001 — a signal failure must not drop the report
            log.warning("턴 신호를 읽지 못했다 %s : %s", meta.session_id[:8], exc)
        workers = read_worker_runs_of(reader, meta.session_id, meta.started, meta.elapsed_wall, self._tool_cap_of)
        summary, detail = self._formatter.format(
            meta, diagnosis, breakdown, usage_rows=usage_rows, measured=measured, trace=trace,
            signals=replace(signals or TurnSignals(), trace_note=trace_note, workers=workers),
        )

        parent_ts = self._publisher.post(self._troubleshoot_channel, None, summary, rich=True)
        if parent_ts:
            self._publisher.post(self._troubleshoot_channel, parent_ts, detail, rich=True)
        else:
            log.error("느린 요청 본문 게시에 실패해 시간 분해를 올리지 않았다")
        return parent_ts

    def _measured_parts(
        self, reader: SessionTranscriptReader, meta: SlowRequestMeta,
    ) -> tuple[StreamBreakdown | None, LangfuseTrace | None, str]:
        """The stream split and the Langfuse side, each dropped on its own failure.

        Neither may take the report down with it: the estimate-based breakdown
        is already assembled by the time these run.
        """
        started = meta.started
        measured: StreamBreakdown | None = None
        trace: LangfuseTrace | None = None
        trace_note = "요청 시작 시각을 몰라 조회하지 않았습니다"
        try:
            measured = self._measured_calculator.compute(
                reader.read(meta.session_id), since_ts=started,
                until_ts=(started + meta.elapsed_wall) if started is not None else None,
            )
        except Exception as exc:  # noqa: BLE001 — contract: a breakdown failure must not drop the report
            log.warning("실측 분해에 실패했다 %s : %s", meta.session_id[:8], exc)
        if started is not None:
            try:
                found = self._trace_reader.lookup(meta.session_id, started, started + meta.elapsed_wall)
                trace, trace_note = found.trace, found.unavailable
            except Exception as exc:  # noqa: BLE001 — a Langfuse failure must not drop the report
                log.warning("랭퓨즈 조회에 실패했다 %s : %s", meta.session_id[:8], type(exc).__name__)
                trace_note = f"랭퓨즈 조회 중 오류가 났습니다({type(exc).__name__})"
        return measured, trace, trace_note


__all__ = [
    "ElapsedDiagnosis",
    "ElapsedDiagnostician",
    "GapDetail",
    "LangfuseTrace",
    "LangfuseTraceReader",
    "SessionContext",
    "SessionContextCalculator",
    "SlowReportFormatter",
    "SlowRequestMeta",
    "SlowRequestReporter",
    "StreamBreakdown",
    "StreamBreakdownCalculator",
    "TimeBreakdown",
    "TimeBreakdownCalculator",
    "TranscriptEvent",
    "TranscriptReaderResolver",
    "TurnSignals",
    "UsageRowBuilder",
    "detect_retries",
    "read_turn_signals",
]
