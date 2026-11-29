"""Per-request time split built from the stream durations the engine records.

slow_report.TimeBreakdownCalculator divides output tokens by
settings.assumed_tokens_per_sec, an upper bound rather than an observed rate:
once the real rate exceeds it, min(gap, tokens/rate) absorbs whole gaps and
everything reads as "explained by output tokens". The Claude transcript carries
how long each thinking block and each tool-argument block streamed, so this
module splits the model's own time four ways from those numbers instead:
thinking, tool input, body, and prefill.

The split is per API round trip (TranscriptEvent.request_id), not per line:
one response is written as several lines that share a request id.

Body and prefill both sit in the same remainder, so cache reads tell them
apart. A round trip ending in a tool call has no text to generate, so its
remainder is prefill, and the tokens-per-second that implies takes the prefill
share out of the text-only round trips.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from ..engine.transcript import TranscriptEvent

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CallDetail:
    """One API round trip, as the time split reads it."""

    start_ts: float
    end_ts: float
    thinking_sec: float
    tool_input_sec: float
    output_tokens: int
    thinking_tokens: int
    cache_read_tokens: int
    tool_names: tuple[str, ...]

    @property
    def wall_sec(self) -> float:
        return max(0.0, self.end_ts - self.start_ts)

    @property
    def residual_sec(self) -> float:
        """Wall time no stream duration accounts for."""
        return max(0.0, self.wall_sec - self.thinking_sec - self.tool_input_sec)

    @property
    def kind_label(self) -> str:
        return ",".join(sorted(set(self.tool_names))) if self.tool_names else "본문만"


@dataclass(frozen=True)
class KindTotal:
    label: str
    calls: int
    wall_sec: float
    thinking_sec: float
    tool_input_sec: float
    residual_sec: float


@dataclass(frozen=True)
class StreamBreakdown:
    """The four shares, plus what they were derived from."""

    thinking_sec: float
    tool_input_sec: float
    body_sec: float
    prefill_sec: float
    calls: Sequence[CallDetail] = ()
    thinking_tokens: int = 0
    body_tokens: int = 0
    cache_read_tokens: int = 0
    #: Cache-read tokens per second of prefill, taken from the tool-call
    #: round trips. None when none of them had a residual to divide by.
    cache_read_rate: float | None = None

    @property
    def total_sec(self) -> float:
        return self.thinking_sec + self.tool_input_sec + self.body_sec + self.prefill_sec

    @property
    def thinking_rate(self) -> float | None:
        """Measured thinking tokens per second — the number assumed_tokens_per_sec guesses at."""
        return self.thinking_tokens / self.thinking_sec if self.thinking_sec > 0 else None

    @property
    def body_rate(self) -> float | None:
        return self.body_tokens / self.body_sec if self.body_sec > 0 else None

    def by_kind(self, top_n: int = 8) -> list[KindTotal]:
        """Totals grouped by which tools the round trip called."""
        groups: dict[str, list[CallDetail]] = {}
        for call in self.calls:
            groups.setdefault(call.kind_label, []).append(call)
        totals = [
            KindTotal(
                label=label,
                calls=len(calls),
                wall_sec=sum(call.wall_sec for call in calls),
                thinking_sec=sum(call.thinking_sec for call in calls),
                tool_input_sec=sum(call.tool_input_sec for call in calls),
                residual_sec=sum(call.residual_sec for call in calls),
            )
            for label, calls in groups.items()
        ]
        totals.sort(key=lambda total: -total.wall_sec)
        return totals[:top_n]

    def longest_calls(self, top_n: int = 3) -> list[CallDetail]:
        return sorted(self.calls, key=lambda call: -call.wall_sec)[:top_n]


@dataclass
class _Accumulator:
    """One request id's lines, folded together as they are read."""

    first_ts: float
    last_ts: float
    thinking_sec: float = 0.0
    tool_input_sec: float = 0.0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cache_read_tokens: int = 0
    tool_names: list[str] = field(default_factory=list)
    measured: bool = False


class StreamBreakdownCalculator:
    """Builds a StreamBreakdown from a transcript, or None when it cannot.

    Returns None rather than zeros whenever the transcript carries no
    stream duration at all: that is every engine but Claude, and a zeroed split
    would read as "streamed nothing" instead of "not recorded".
    """

    def compute(
        self,
        events: Sequence[TranscriptEvent],
        since_ts: float | None = None,
        until_ts: float | None = None,
    ) -> StreamBreakdown | None:
        """until_ts cuts off round trips that started after the request ended.

        A resumed session file keeps growing, so re-running this on an old
        request would otherwise fold later requests into it.
        """
        ordered = sorted(events, key=lambda event: event.ts)
        if not ordered:
            return None
        calls = self._calls(ordered, since_ts, until_ts)
        if not calls:
            return None
        if not any(call.thinking_sec or call.tool_input_sec for call in calls):
            return None

        thinking = sum(call.thinking_sec for call in calls)
        tool_input = sum(call.tool_input_sec for call in calls)
        text_only = [call for call in calls if not call.tool_names]
        with_tools = [call for call in calls if call.tool_names]

        tool_residual = sum(call.residual_sec for call in with_tools)
        tool_cache = sum(call.cache_read_tokens for call in with_tools)
        rate = tool_cache / tool_residual if tool_residual > 0 and tool_cache > 0 else None

        body = 0.0
        for call in text_only:
            # Without a rate there is nothing to take out, so the whole
            # remainder is booked as body rather than guessed at.
            share = call.cache_read_tokens / rate if rate else 0.0
            body += max(0.0, call.residual_sec - share)
        prefill = sum(call.residual_sec for call in calls) - body

        return StreamBreakdown(
            thinking_sec=thinking,
            tool_input_sec=tool_input,
            body_sec=body,
            prefill_sec=max(0.0, prefill),
            calls=tuple(calls),
            thinking_tokens=sum(call.thinking_tokens for call in calls),
            body_tokens=sum(call.output_tokens - call.thinking_tokens for call in text_only),
            cache_read_tokens=sum(call.cache_read_tokens for call in calls),
            cache_read_rate=rate,
        )

    @staticmethod
    def _calls(
        ordered: Sequence[TranscriptEvent], since_ts: float | None, until_ts: float | None = None,
    ) -> list[CallDetail]:
        """Folds assistant lines into one entry per request id.

        A round trip starts when the engine was handed control, which is the
        last event before its first line — the prompt, or the tool result that
        resumed it. Subagent lines are skipped: that wall time already sits
        inside the parent's tool call.
        """
        groups: dict[str, _Accumulator] = {}
        order: list[str] = []
        previous_ts: dict[str, float] = {}
        last_ts: float | None = None
        for event in ordered:
            if event.role != "assistant" or event.sidechain or not event.request_id:
                if not event.sidechain:
                    last_ts = event.ts
                continue
            key = event.request_id
            group = groups.get(key)
            if group is None:
                group = _Accumulator(first_ts=event.ts, last_ts=event.ts)
                groups[key] = group
                order.append(key)
                previous_ts[key] = last_ts if last_ts is not None else event.ts
            group.last_ts = max(group.last_ts, event.ts)
            if event.thinking_stream_sec is not None:
                group.thinking_sec += event.thinking_stream_sec
                group.measured = True
            if event.tool_input_stream_sec is not None:
                group.tool_input_sec += event.tool_input_stream_sec
                group.measured = True
            # One response repeats its usage on every line it was written as;
            # the largest is that response's total, so max avoids both
            # double-counting and dropping it.
            group.output_tokens = max(group.output_tokens, event.output_tokens or 0)
            group.thinking_tokens = max(group.thinking_tokens, event.thinking_tokens or 0)
            group.cache_read_tokens = max(group.cache_read_tokens, event.cache_read_tokens or 0)
            if event.kind == "tool_use":
                group.tool_names.append(event.brief.split(" ", 1)[0] if event.brief else "?")
            last_ts = event.ts

        calls = []
        for key in order:
            group = groups[key]
            if since_ts is not None and group.last_ts < since_ts:
                continue
            if until_ts is not None and group.first_ts > until_ts:
                continue
            calls.append(CallDetail(
                start_ts=previous_ts[key],
                end_ts=group.last_ts,
                thinking_sec=group.thinking_sec,
                tool_input_sec=group.tool_input_sec,
                output_tokens=group.output_tokens,
                thinking_tokens=group.thinking_tokens,
                cache_read_tokens=group.cache_read_tokens,
                tool_names=tuple(group.tool_names),
            ))
        return calls


__all__ = [
    "CallDetail",
    "KindTotal",
    "StreamBreakdown",
    "StreamBreakdownCalculator",
]
