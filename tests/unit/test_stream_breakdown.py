"""The four-way stream split, and the Langfuse side of the slow-request report."""

from __future__ import annotations

import subprocess

from slack_cli_agent.engine.transcript import TranscriptEvent
from slack_cli_agent.observability.langfuse_trace import LangfuseTraceReader
from slack_cli_agent.observability.stream_breakdown import StreamBreakdownCalculator


def _user(ts: float) -> TranscriptEvent:
    return TranscriptEvent(ts=ts, role="user", kind="tool_result", brief="", output_tokens=None)


def _assistant(
    ts: float,
    request_id: str,
    *,
    kind: str = "tool_use",
    brief: str = "Bash ls",
    thinking_sec: float | None = None,
    tool_input_sec: float | None = None,
    output_tokens: int = 100,
    thinking_tokens: int = 0,
    cache_read: int = 1000,
    sidechain: bool = False,
) -> TranscriptEvent:
    return TranscriptEvent(
        ts=ts, role="assistant", kind=kind, brief=brief, output_tokens=output_tokens,
        cache_read_tokens=cache_read, request_id=request_id,
        thinking_stream_sec=thinking_sec, tool_input_stream_sec=tool_input_sec,
        thinking_tokens=thinking_tokens, sidechain=sidechain,
    )


def test_no_stream_durations_yields_none() -> None:
    """Another engine's transcript must read as "not recorded", not as zeros."""
    events = [_user(0), _assistant(5, "req1")]
    assert StreamBreakdownCalculator().compute(events) is None


def test_shares_add_up_to_the_round_trips_wall_time() -> None:
    events = [
        _user(0),
        _assistant(10, "req1", thinking_sec=6.0, kind="thinking"),
        _assistant(14, "req1", tool_input_sec=3.0),
        _user(20),
        _assistant(30, "req2", kind="text", brief="", output_tokens=700, cache_read=5000),
    ]
    breakdown = StreamBreakdownCalculator().compute(events)
    assert breakdown is not None
    assert breakdown.thinking_sec == 6.0
    assert breakdown.tool_input_sec == 3.0
    wall = sum(call.wall_sec for call in breakdown.calls)
    assert abs(breakdown.total_sec - wall) < 1e-6
    # req1 kept 5.0s of residual over 1000 cache reads, so req2's 5000 reads
    # account for 25s of its 10s gap: body is floored at 0 rather than negative.
    assert breakdown.body_sec == 0.0


def test_text_only_call_keeps_its_body_time_without_a_cache_rate() -> None:
    """With no tool round trip there is no rate to subtract, so the whole
    remainder is body time rather than a guess.
    """
    events = [
        _user(0),
        _assistant(4, "req1", kind="thinking", thinking_sec=2.0, thinking_tokens=60),
        _assistant(10, "req1", kind="text", brief="", output_tokens=400),
    ]
    breakdown = StreamBreakdownCalculator().compute(events)
    assert breakdown is not None
    assert breakdown.cache_read_rate is None
    assert breakdown.body_sec == 8.0
    assert breakdown.thinking_rate == 30.0
    # Body tokens are the round trip's output minus what thinking took.
    assert breakdown.body_tokens == 340


def test_subagent_lines_are_not_counted_again() -> None:
    """A subagent's wall time already sits inside the parent's tool call."""
    events = [
        _user(0),
        _assistant(5, "req1", tool_input_sec=2.0, brief="Agent go"),
        _assistant(8, "sub1", thinking_sec=99.0, sidechain=True),
        _user(30),
        _assistant(33, "req2", tool_input_sec=1.0),
    ]
    breakdown = StreamBreakdownCalculator().compute(events)
    assert breakdown is not None
    assert [call.kind_label for call in breakdown.calls] == ["Agent", "Bash"]
    assert breakdown.thinking_sec == 0.0


def test_until_ts_drops_a_later_request_from_the_same_session_file() -> None:
    events = [
        _user(0),
        _assistant(5, "req1", tool_input_sec=2.0),
        _user(100),
        _assistant(105, "req2", tool_input_sec=4.0),
    ]
    breakdown = StreamBreakdownCalculator().compute(events, since_ts=0, until_ts=50)
    assert breakdown is not None
    assert len(breakdown.calls) == 1
    assert breakdown.tool_input_sec == 2.0


def test_one_response_written_as_several_lines_counts_its_usage_once() -> None:
    events = [
        _user(0),
        _assistant(3, "req1", kind="thinking", thinking_sec=3.0, output_tokens=500, thinking_tokens=200),
        _assistant(6, "req1", tool_input_sec=1.0, output_tokens=500, thinking_tokens=200),
    ]
    breakdown = StreamBreakdownCalculator().compute(events)
    assert breakdown is not None
    assert breakdown.thinking_tokens == 200


class _Trace:
    """A query command stub: records the words it was called with."""

    def __init__(self, stdout: str, returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.called: list[str] = []

    def __call__(self, args, **kwargs):
        self.called = list(args)
        return subprocess.CompletedProcess(args, self.returncode, self.stdout, "")


_ROWS = "\n".join([
    "SUB\tSubagent: 묶음 0\t183\t24\t179.4\t32806\t1255679\t24\t3.7",
    "TOOL\t메인\tAgent\t8\t897\t183",
    "TOOL\t하위\tBash\t96\t19.7\t0.7",
    "GEN\t메인\t51\t562.1\t47781\t5744242",
    "GEN\t하위\t103\t876.8\t148648\t3829047",
])


def test_disabled_reader_never_runs_a_query(monkeypatch) -> None:
    stub = _Trace(_ROWS)
    monkeypatch.setattr(subprocess, "run", stub)
    assert LangfuseTraceReader(enabled=False).read("sess", 0, 10) is None
    assert stub.called == []


def test_rows_parse_into_subagents_tools_and_generations(monkeypatch) -> None:
    stub = _Trace(_ROWS)
    monkeypatch.setattr(subprocess, "run", stub)
    trace = LangfuseTraceReader(enabled=True).read("sess", 100, 200)
    assert trace is not None
    assert trace.subagents[0].name == "Subagent: 묶음 0"
    assert trace.subagents[0].llm_calls == 24
    assert trace.subagent_wall_sec == 183.0
    assert trace.subagent_output_tokens == 32806
    assert [(tool.scope, tool.name, tool.calls) for tool in trace.tools] == [
        ("메인", "Agent", 8), ("하위", "Bash", 96),
    ]
    main = trace.scope_generation("메인")
    assert main is not None and main.cache_read_tokens == 5744242
    # The session id and both bounds go in as query parameters, never spliced
    # into the SQL text.
    assert any(word.startswith("--param_session=sess") for word in stub.called)


def test_failed_query_reads_as_no_trace(monkeypatch) -> None:
    monkeypatch.setattr(subprocess, "run", _Trace("", returncode=1))
    assert LangfuseTraceReader(enabled=True).read("sess", 0, 10) is None


def test_unparseable_row_does_not_drop_the_rest(monkeypatch) -> None:
    rows = "SUB\tbad\tNaNish\tx\ty\tz\tw\tv\tu\n" + _ROWS
    monkeypatch.setattr(subprocess, "run", _Trace(rows))
    trace = LangfuseTraceReader(enabled=True).read("sess", 0, 10)
    assert trace is not None
    assert len(trace.subagents) == 1


def _tool_calls(pairs: list[tuple[int, float]]) -> list[TranscriptEvent]:
    """One tool round trip per (cache_read, residual_sec); thinking takes 1s of each."""
    events = [_user(0)]
    ts = 0.0
    for index, (cache, residual) in enumerate(pairs):
        ts += residual + 1.0
        events.append(_assistant(ts, f"r{index}", thinking_sec=1.0, cache_read=cache))
        ts += 1.0
        events.append(_user(ts))
    return events


def test_low_correlation_leaves_body_and_prefill_unsplit() -> None:
    events = _tool_calls([(1000, 5.0), (9000, 5.0), (5000, 9.0), (5000, 1.0)])
    events += [
        _assistant(events[-1].ts + 6, "text", kind="text", brief="", output_tokens=300, cache_read=2000),
    ]
    breakdown = StreamBreakdownCalculator().compute(events)
    assert breakdown is not None
    assert breakdown.cache_read_correlation is not None
    assert abs(breakdown.cache_read_correlation) < 0.3
    assert breakdown.residual_split is False
    assert breakdown.body_sec == 0.0
    assert breakdown.prefill_sec == 0.0
    wall = sum(call.wall_sec for call in breakdown.calls)
    assert abs(breakdown.total_sec - wall) < 1e-6
    assert breakdown.unsplit_sec > 0


def test_high_correlation_still_splits() -> None:
    events = _tool_calls([(1000, 1.0), (5000, 5.0), (9000, 9.0)])
    breakdown = StreamBreakdownCalculator().compute(events)
    assert breakdown is not None
    assert breakdown.cache_read_correlation is not None
    assert breakdown.cache_read_correlation > 0.9
    assert breakdown.residual_split is True
    assert breakdown.unsplit_sec == 0.0


def test_stream_longer_than_wall_is_scaled_down() -> None:
    events = [
        _user(0),
        _assistant(0, "req1", thinking_sec=2.0, tool_input_sec=2.0),
        _user(10),
        _assistant(14, "req2", thinking_sec=1.0, tool_input_sec=1.0),
        _assistant(20, "req3", thinking_sec=8.0, tool_input_sec=4.0),
    ]
    breakdown = StreamBreakdownCalculator().compute(events)
    assert breakdown is not None
    first, second, third = breakdown.calls
    assert first.wall_sec == 0.0
    assert first.thinking_sec == 0.0 and first.tool_input_sec == 0.0
    assert second.scaled is False
    assert third.scaled is True
    assert third.thinking_sec + third.tool_input_sec <= third.wall_sec + 1e-9
    assert abs(third.thinking_sec / third.tool_input_sec - 2.0) < 1e-9
    assert breakdown.scaled_calls == 2


def test_negative_body_tokens_are_floored_at_zero() -> None:
    events = [
        _user(0),
        _assistant(5, "req1", kind="thinking", thinking_sec=2.0, thinking_tokens=900),
        _assistant(8, "req1", kind="text", brief="", output_tokens=100, thinking_tokens=900),
    ]
    breakdown = StreamBreakdownCalculator().compute(events)
    assert breakdown is not None
    assert breakdown.body_tokens == 0


def test_calls_without_a_stream_record_are_counted() -> None:
    events = [
        _user(0),
        _assistant(5, "req1", thinking_sec=3.0, thinking_tokens=90, kind="thinking"),
        _user(6),
        _assistant(9, "req2", thinking_tokens=500),
        _user(10),
        _assistant(13, "req3", thinking_tokens=500),
    ]
    breakdown = StreamBreakdownCalculator().compute(events)
    assert breakdown is not None
    assert breakdown.unmeasured_calls == 2
    # Tokens of calls with no recorded stream must not inflate the rate.
    assert breakdown.thinking_tokens == 90
    assert breakdown.thinking_rate == 30.0


def test_measured_report_lines_for_unsplit_scaled_and_unmeasured() -> None:
    from slack_cli_agent.observability.slow_report import SlowReportFormatter

    events = _tool_calls([(1000, 5.0), (9000, 5.0), (5000, 9.0), (5000, 1.0)])
    events += [_assistant(events[-1].ts + 3, "nostream", thinking_tokens=10)]
    breakdown = StreamBreakdownCalculator().compute(events)
    assert breakdown is not None
    text = SlowReportFormatter(40.0)._format_measured(breakdown)
    assert "본문+프리필(미분리)" in text
    assert "스트리밍 실측 없는 호출" not in text
    assert "초당 40개" not in text


def test_trace_tables_are_capped_with_a_remainder_row() -> None:
    from slack_cli_agent.observability.slow_report import SlowReportFormatter

    rows: list[tuple[str, ...]] = [(str(i), "x") for i in range(13)]
    capped = SlowReportFormatter._capped(rows, 2)
    assert len(capped) == 11
    assert capped[-1] == ("외 3건", "")


def test_langfuse_reader_exception_does_not_drop_the_report() -> None:
    from types import SimpleNamespace
    from typing import cast

    from slack_cli_agent.engine.transcript import SessionTranscriptReader
    from slack_cli_agent.observability.langfuse_trace import LangfuseTraceReader
    from slack_cli_agent.observability.slow_report import SlowRequestMeta, SlowRequestReporter

    class _Boom:
        def read(self, *args):
            raise RuntimeError("secret detail")

    class _Reader:
        def read(self, session_id):
            return []

    reporter = object.__new__(SlowRequestReporter)
    reporter._measured_calculator = StreamBreakdownCalculator()
    reporter._trace_reader = cast(LangfuseTraceReader, _Boom())
    meta = SimpleNamespace(session_id="abcdefghij", started=1.0, elapsed_wall=5.0)
    measured, trace, _note = reporter._measured_parts(
        cast(SessionTranscriptReader, _Reader()), cast(SlowRequestMeta, meta),
    )
    assert measured is None and trace is None
