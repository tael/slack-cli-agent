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
