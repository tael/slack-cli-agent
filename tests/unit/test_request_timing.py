"""Per-request time breakdown, observability/request_timing.py.

Checks that the breakdown divides the request's wall-clock time with no gaps so the
items sum to elapsed, and that subagent, MCP, hook, final-review rewrite and startup
time each land in their own item.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_pipeline import build_pipeline, make_ctx, ok_response

from slack_cli_agent.engine.transcript import (
    ClaudeTranscriptReader,
    SessionTranscriptReader,
    TimingEvent,
    TranscriptEvent,
)
from slack_cli_agent.guard.plan_agent import PLANNER_NAME
from slack_cli_agent.observability.langfuse_stage_spans import turn_trace_id
from slack_cli_agent.observability.request_timing import (
    PART_KEYS,
    RequestTimingCalculator,
    attribute,
    tool_category,
)


def _ev(ts: float, kind: str, **kw: Any) -> TimingEvent:
    return TimingEvent(ts=ts, kind=kind, **kw)


class Test_ToolClassification:
    def test_separates_subagent_mcp_and_general_tools(self) -> None:
        assert tool_category("Task") == "subagent_sec"
        assert tool_category("Agent") == "subagent_sec"
        assert tool_category(PLANNER_NAME) == "plan_sec"
        assert tool_category("mcp__slack__read") == "mcp_sec"
        assert tool_category("Bash") == "tool_sec"


class Test_TimeSplitting:
    def _full_request(self) -> list[TimingEvent]:
        # Starts at 100, engine up at 110, first model request at 130.
        return [
            _ev(105, "assistant"),  # earlier request's line, outside the window, discarded
            _ev(120, "other"),  # queued, starting up
            _ev(130, "api_request"),
            _ev(140, "tool_use", tool_uses=(("a", "Bash"), ("b", "Bash"))),
            _ev(150, "tool_result", tool_results=("a",)),
            # Time between two results is tool time too.
            _ev(155, "tool_result", tool_results=("b",)),
            _ev(155, "hook", hook_sec=2.0),  # PostToolUse hook, written after the result
            _ev(155, "api_request"),
            _ev(165, "tool_use", tool_uses=(("c", "Agent"),)),
            _ev(225, "tool_result", tool_results=("c",)),
            _ev(225, "api_request"),
            _ev(230, "tool_use", tool_uses=(("d", "mcp__db__query"),)),
            _ev(250, "tool_result", tool_results=("d",)),
            _ev(250, "api_request"),
            _ev(260, "assistant"),
            _ev(261, "hook", hook_sec=1.0),  # Stop hook summary
            _ev(261, "stop_block"),
            _ev(261, "api_request"),
            _ev(281, "assistant"),
        ]

    def test_subagent_wait_after_a_rewrite_is_subagent_time(self) -> None:
        events = [
            _ev(10, "api_request"),
            _ev(20, "assistant"),
            _ev(21, "stop_block"),
            _ev(21, "api_request"),
            _ev(25, "tool_use", tool_uses=(("w", "Agent"),)),
            _ev(85, "tool_result", tool_results=("w",)),
            _ev(85, "api_request"),
            _ev(95, "tool_use", tool_uses=(("t", "Bash"),)),
            _ev(100, "tool_result", tool_results=("t",)),
            _ev(110, "assistant"),
        ]
        timing = attribute(events, start=0, engine_start=0, engine_end=110)
        assert timing.subagent_sec == pytest.approx(60)
        # The model turns and the plain tool call around the worker stay review time.
        assert timing.finish_review_sec == pytest.approx(4 + 10 + 5 + 10)
        assert timing.parts_sum == pytest.approx(110)

    def test_item_sum_equals_elapsed(self) -> None:
        timing = attribute(
            self._full_request(), start=100, engine_start=110, engine_end=290, end=292,
            queue_wait_sec=4.0, mono_elapsed=190,
        )
        assert timing.elapsed_sec == 192
        assert timing.parts_sum == pytest.approx(192)
        assert timing.pre_engine_sec == pytest.approx(10)
        assert timing.startup_sec == pytest.approx(20)
        # 130-140 + 155-165 + 225-230 + 250-260 + 260-261, less 1s of hook time
        assert timing.model_api_sec == pytest.approx(10 + 10 + 5 + 10 + 0)
        assert timing.tool_sec == pytest.approx(15 - 2)
        assert timing.subagent_sec == pytest.approx(60)
        assert timing.mcp_sec == pytest.approx(20)
        assert timing.hook_sec == pytest.approx(3)
        assert timing.finish_review_sec == pytest.approx(20)
        assert timing.finish_review_blocks == 1
        assert timing.other_sec == pytest.approx(9 + 2)
        assert timing.unattributed_sec == 0
        assert timing.queue_wait_sec == 4.0
        assert timing.wall_minus_mono_sec == pytest.approx(2)
        assert timing.transcript is True

    def test_a_parallel_call_goes_to_the_subagent_first(self) -> None:
        events = [
            _ev(10, "api_request"),
            _ev(11, "tool_use", tool_uses=(("a", "Bash"), ("b", "Task"), ("c", "mcp__x__y"))),
            _ev(21, "tool_result", tool_results=("a", "b", "c")),
        ]
        timing = attribute(events, start=10, engine_start=10, engine_end=21)
        assert timing.subagent_sec == pytest.approx(10)
        assert timing.tool_sec == 0
        assert timing.mcp_sec == 0

    def test_result_without_id_closes_the_oldest_call(self) -> None:
        events = [
            _ev(0, "tool_use", tool_uses=(("#1", "Bash"),)),
            _ev(5, "tool_result"),
            _ev(8, "assistant"),
        ]
        timing = attribute(events, start=0, engine_start=0, engine_end=8)
        assert timing.tool_sec == pytest.approx(5)
        assert timing.model_api_sec == pytest.approx(3)

    def test_engine_time_stays_unclassified_without_session_record(self) -> None:
        timing = attribute([], start=0, engine_start=3, engine_end=50, queue_wait_sec=None)
        assert timing.pre_engine_sec == pytest.approx(3)
        assert timing.unattributed_sec == pytest.approx(47)
        assert timing.parts_sum == pytest.approx(50)
        assert timing.transcript is False

    def test_audit_dict_carries_all_items_and_sum(self) -> None:
        record = attribute([], start=0, engine_start=0, engine_end=1, queue_wait_sec=2.5).as_audit_dict()
        for key in PART_KEYS:
            assert key in record
        assert record["queue_wait_sec"] == 2.5
        assert record["parts_sum_sec"] == record["elapsed_sec"] == 1
        json.dumps(record)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def _write_claude_transcript(home: Path, workdir: Path, session_id: str, lines: list[dict[str, Any]]) -> None:
    reader = ClaudeTranscriptReader(workdir, home=home)
    path = reader.transcript_path(session_id)
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")


class Test_ClaudeTranscriptReading:
    def test_reads_all_lines_needed_for_timing(self, tmp_path: Path) -> None:
        workdir = tmp_path / "work"
        t0 = 1_800_000_000.0
        lines: list[dict[str, Any]] = [
            {"type": "assistant", "timestamp": _iso(t0 - 500), "message": {"content": [{"type": "text"}]}},
            {"type": "queue-operation", "operation": "enqueue", "timestamp": _iso(t0)},
            {"type": "api-request", "timestamp": _iso(t0 + 1)},
            {"type": "assistant", "timestamp": _iso(t0 + 2), "isSidechain": False, "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "Agent", "input": {}},
            ]}},
            # The subagent's own lines are already covered by the parent's Agent call.
            {"type": "assistant", "timestamp": _iso(t0 + 3), "isSidechain": True, "message": {"content": [
                {"type": "tool_use", "id": "s1", "name": "Bash", "input": {}},
            ]}},
            {"type": "user", "timestamp": _iso(t0 + 9), "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1"},
            ]}},
            {"type": "attachment", "timestamp": _iso(t0 + 9), "attachment": {
                "type": "hook_success", "hookEvent": "PostToolUse", "durationMs": 40,
            }},
            {"type": "attachment", "timestamp": _iso(t0 + 10), "attachment": {
                "type": "hook_blocking_error", "hookEvent": "Stop",
            }},
            {"type": "system", "subtype": "stop_hook_summary", "timestamp": _iso(t0 + 10),
             "hookInfos": [{"durationMs": 96}, {"durationMs": 4}]},
        ]
        _write_claude_transcript(tmp_path, workdir, "sess", lines)
        events = ClaudeTranscriptReader(workdir, home=tmp_path).read_timing("sess", since_ts=t0)
        assert [event.kind for event in events] == [
            "other", "api_request", "tool_use", "tool_result", "hook", "stop_block", "hook",
        ]
        assert events[2].tool_uses == (("t1", "Agent"),)
        assert events[3].tool_results == ("t1",)
        assert events[4].hook_sec == pytest.approx(0.04)
        assert events[6].hook_sec == pytest.approx(0.1)

    def test_empty_list_without_record(self, tmp_path: Path) -> None:
        assert ClaudeTranscriptReader(tmp_path, home=tmp_path).read_timing("none") == []


class _OnlyReadReader(SessionTranscriptReader):
    def read(self, session_id: str) -> list[TranscriptEvent]:
        return [
            TranscriptEvent(ts=1, role="user", kind="text", brief="", output_tokens=None),
            TranscriptEvent(ts=2, role="assistant", kind="tool_use", brief="shell ls", output_tokens=None),
            TranscriptEvent(ts=5, role="user", kind="tool_result", brief="", output_tokens=None),
            TranscriptEvent(ts=7, role="assistant", kind="text", brief="", output_tokens=None),
        ]


class Test_BasicReading:
    def test_engine_with_only_read_also_separates_tool_and_model(self) -> None:
        events = _OnlyReadReader().read_timing("s")
        timing = attribute(events, start=0, engine_start=0, engine_end=7)
        assert timing.startup_sec == pytest.approx(1)
        assert timing.tool_sec == pytest.approx(3)
        assert timing.model_api_sec == pytest.approx(3)


class _ExplodingReader(_OnlyReadReader):
    def read_timing(self, session_id: str, since_ts: float | None = None) -> list[TimingEvent]:
        raise OSError("boom")


class Test_Calculator:
    def test_row_remains_even_if_reading_blows_up(self) -> None:
        calc = RequestTimingCalculator(lambda engine: _ExplodingReader())
        timing = calc.compute(engine="claude", session_id="s", start=0, engine_start=1, engine_end=9)
        assert timing.unattributed_sec == pytest.approx(8)

    def test_not_read_without_session_id(self) -> None:
        def resolver(engine: str) -> SessionTranscriptReader:
            raise AssertionError("읽으면 안 된다")

        timing = RequestTimingCalculator(resolver).compute(
            engine="", session_id="", start=0, engine_start=0, engine_end=2,
        )
        assert timing.unattributed_sec == pytest.approx(2)


class _FixedReader(SessionTranscriptReader):
    def __init__(self) -> None:
        self.asked: list[tuple[str, float | None]] = []

    def read(self, session_id: str) -> list[TranscriptEvent]:
        return []

    def read_timing(self, session_id: str, since_ts: float | None = None) -> list[TimingEvent]:
        self.asked.append((session_id, since_ts))
        assert since_ts is not None
        return [
            TimingEvent(ts=since_ts + 1, kind="api_request"),
            TimingEvent(ts=since_ts + 2, kind="tool_use", tool_uses=(("x", "Task"),)),
            TimingEvent(ts=since_ts + 6, kind="tool_result", tool_results=("x",)),
        ]


class Test_pipeline_record:
    def _clock(self, start: float):
        state = {"t": start}

        def now() -> float:
            state["t"] += 10.0
            return state["t"]

        return now

    def test_request_record_carries_time_breakdown(self, tmp_path: Path) -> None:
        reader = _FixedReader()
        pipeline, deps = build_pipeline(
            responses=[ok_response(session_id="sess-1")], tmp_path=tmp_path,
            now=self._clock(1_700_000_000.0),
            request_timing=RequestTimingCalculator(lambda engine: reader),
        )
        pipeline.handle(make_ctx())
        record = deps["audit"].records[-1]
        breakdown = record["time_breakdown"]
        assert breakdown["parts_sum_sec"] == pytest.approx(record["elapsed"], abs=0.05)
        assert breakdown["subagent_sec"] == pytest.approx(4)
        assert breakdown["transcript"] is True
        # From message post time to processing start; present even when not a requeue.
        assert breakdown["queue_wait_sec"] is not None
        assert breakdown["queue_wait_sec"] > 0
        # The old field is unchanged.
        assert "queue_wait_sec" in record and record["queue_wait_sec"] is None
        assert reader.asked and reader.asked[0][0] == "sess-1"

    def test_request_record_carries_e2e_intervals(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(session_id="sess-1")], tmp_path=tmp_path,
            now=self._clock(1_700_000_000.0),
            request_timing=RequestTimingCalculator(lambda engine: _FixedReader()),
        )
        pipeline.handle(make_ctx())
        e2e = deps["audit"].records[-1]["e2e_sec"]
        assert set(e2e) >= {"handler_sec", "post_engine_sec", "total_sec", "residual_sec"}
        assert e2e["handler_sec"] == pytest.approx(deps["audit"].records[-1]["elapsed"])
        assert e2e["post_engine_sec"] is not None
        assert "pre_record" in deps["audit"].records[-1]["stage_sec"]

    def test_no_calculator_means_no_field_inserted(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx())
        assert "time_breakdown" not in deps["audit"].records[-1]


def _tool_line(ts: float, msg_id: str, *tool_ids: str, sidechain: bool = False) -> dict[str, Any]:
    """One tool_use block of a response written as one line. The CLI splits lines of the same message.id."""
    return {
        "type": "assistant", "timestamp": _iso(ts), "isSidechain": sidechain,
        "message": {"id": msg_id, "content": [
            {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {}} for tool_id in tool_ids
        ]},
    }


class Test_PlannerTime:
    T0 = 1_800_000_000.0

    def _agent_line(self, ts: float, tool_id: str, subagent: str) -> dict[str, Any]:
        return {
            "type": "assistant", "timestamp": _iso(ts),
            "message": {"id": f"m{tool_id}", "content": [
                {"type": "tool_use", "id": tool_id, "name": "Agent", "input": {"subagent_type": subagent}},
            ]},
        }

    def _result(self, ts: float, tool_id: str) -> dict[str, Any]:
        return {
            "type": "user", "timestamp": _iso(ts),
            "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": "ok"}]},
        }

    def test_planner_time_goes_to_plan_sec_and_a_worker_call_to_subagent_sec(self, tmp_path: Path) -> None:
        t0 = self.T0
        workdir = tmp_path / "work"
        _write_claude_transcript(tmp_path, workdir, "sess", [
            {"type": "api-request", "timestamp": _iso(t0 + 1)},
            self._agent_line(t0 + 2, "p1", PLANNER_NAME),
            self._result(t0 + 7, "p1"),
            self._agent_line(t0 + 8, "w1", "lookup"),
            self._result(t0 + 20, "w1"),
        ])
        reader = ClaudeTranscriptReader(workdir, home=tmp_path)
        timing = RequestTimingCalculator(lambda engine: reader).compute(
            engine="claude", session_id="sess", start=t0 - 1, engine_start=t0, engine_end=t0 + 30,
        )
        assert timing.plan_sec == pytest.approx(5)
        assert timing.subagent_sec == pytest.approx(12)
        assert timing.parts_sum == pytest.approx(timing.elapsed_sec)


class Test_ToolCallRoundTripCount:
    T0 = 1_800_000_000.0

    def _compute(self, tmp_path: Path, lines: list[dict[str, Any]]):
        workdir = tmp_path / "work"
        _write_claude_transcript(tmp_path, workdir, "sess", lines)
        reader = ClaudeTranscriptReader(workdir, home=tmp_path)
        return RequestTimingCalculator(lambda engine: reader).compute(
            engine="claude", session_id="sess", start=self.T0 - 1, engine_start=self.T0,
            engine_end=self.T0 + 30,
        )

    def test_lines_with_same_message_id_form_one_round_trip(self, tmp_path: Path) -> None:
        t0 = self.T0
        timing = self._compute(tmp_path, [
            {"type": "api-request", "timestamp": _iso(t0 + 1)},
            _tool_line(t0 + 2, "msg_A", "a1"),
            _tool_line(t0 + 2.1, "msg_A", "a2"),  # second line of the same response
            _tool_line(t0 + 8, "msg_B", "b1"),
        ])
        assert timing.tool_round_trips == 2
        assert timing.tool_calls == 3
        assert timing.tools_per_round_trip == 1.5
        assert timing.tool_audit_fields() == {
            "tool_round_trips": 2, "tool_calls": 3, "tools_per_round_trip": 1.5,
        }

    def test_two_blocks_on_one_line_still_count_tool_calls_as_the_block_count(self, tmp_path: Path) -> None:
        timing = self._compute(tmp_path, [_tool_line(self.T0 + 2, "msg_A", "a1", "a2", "a3")])
        assert (timing.tool_round_trips, timing.tool_calls) == (1, 3)
        assert timing.tools_per_round_trip == 3.0

    def test_does_not_count_sidechain(self, tmp_path: Path) -> None:
        t0 = self.T0
        timing = self._compute(tmp_path, [
            _tool_line(t0 + 2, "msg_A", "a1"),
            _tool_line(t0 + 3, "msg_S", "s1", "s2", sidechain=True),
        ])
        assert (timing.tool_round_trips, timing.tool_calls) == (1, 1)

    def test_does_not_count_lines_of_previous_request(self, tmp_path: Path) -> None:
        timing = self._compute(tmp_path, [
            _tool_line(self.T0 - 500, "msg_OLD", "o1"),
            _tool_line(self.T0 + 2, "msg_A", "a1"),
        ])
        assert (timing.tool_round_trips, timing.tool_calls) == (1, 1)

    def test_no_tool_call_gives_0_and_ratio_is_null(self, tmp_path: Path) -> None:
        timing = self._compute(tmp_path, [
            {"type": "assistant", "timestamp": _iso(self.T0 + 2),
             "message": {"id": "msg_A", "content": [{"type": "text", "text": "hi"}]}},
        ])
        assert (timing.tool_round_trips, timing.tool_calls) == (0, 0)
        assert timing.tools_per_round_trip is None

    def test_all_null_without_session_record(self, tmp_path: Path) -> None:
        reader = ClaudeTranscriptReader(tmp_path / "work", home=tmp_path)
        timing = RequestTimingCalculator(lambda engine: reader).compute(
            engine="claude", session_id="none", start=0, engine_start=1, engine_end=9,
        )
        assert timing.tool_audit_fields() == {
            "tool_round_trips": None, "tool_calls": None, "tools_per_round_trip": None,
        }

    def test_null_when_a_line_has_no_message_id(self) -> None:
        timing = attribute(
            [_ev(5, "tool_use", tool_uses=(("x", "Bash"),))], start=0, engine_start=1, engine_end=9,
        )
        assert timing.tool_round_trips is None and timing.tool_calls is None

    def test_counter_failure_does_not_stop_decomposition_and_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import slack_cli_agent.observability.request_timing as module

        def boom(window: Any) -> Any:
            raise RuntimeError("boom")

        monkeypatch.setattr(module, "count_tool_round_trips", boom)
        timing = attribute([_ev(5, "api_request")], start=0, engine_start=1, engine_end=9)
        assert timing.tool_audit_fields()["tool_round_trips"] is None
        assert timing.transcript is True

    def test_three_fields_are_carried_in_pipeline_record(self, tmp_path: Path) -> None:
        class _IdReader(_FixedReader):
            def read_timing(self, session_id: str, since_ts: float | None = None) -> list[TimingEvent]:
                assert since_ts is not None
                return [
                    TimingEvent(ts=since_ts + 1, kind="tool_use", tool_uses=(("a", "Bash"), ("b", "Bash")),
                                message_id="m1"),
                    TimingEvent(ts=since_ts + 2, kind="tool_use", tool_uses=(("c", "Bash"),), message_id="m2"),
                ]

        reader = _IdReader()
        pipeline, deps = build_pipeline(
            responses=[ok_response(session_id="sess-1")], tmp_path=tmp_path,
            now=Test_pipeline_record()._clock(1_700_000_000.0),
            request_timing=RequestTimingCalculator(lambda engine: reader),
        )
        pipeline.handle(make_ctx())
        record = deps["audit"].records[-1]
        assert (record["tool_round_trips"], record["tool_calls"], record["tools_per_round_trip"]) == (2, 3, 1.5)

    def test_no_calculator_means_no_field_inserted(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx())
        assert "tool_round_trips" not in deps["audit"].records[-1]


class Test_StageMarks:
    def test_stages_are_the_gaps_between_marks_and_add_up(self) -> None:
        from slack_cli_agent.observability.stage_marks import StageMarks

        times = iter([1.0, 3.5, 4.0])
        marks = StageMarks(lambda: next(times), origin=0.0)
        marks.mark("a")
        marks.mark("b")
        marks.mark("a")
        marks.mark("c")
        out = marks.as_audit_dict()
        assert out == {"a": 1.0, "b": 2.5, "c": 0.5, "total_sec": 4.0}

    def test_unwired_marks_record_nothing(self) -> None:
        from slack_cli_agent.observability.stage_marks import StageMarks

        marks = StageMarks()
        marks.mark("a")
        assert marks.as_audit_dict() == {"total_sec": 0}


class Test_pipeline_stage_sec:
    def test_request_row_names_the_stages_of_the_handler(self, tmp_path: Path) -> None:
        reader = _FixedReader()
        pipeline, deps = build_pipeline(
            responses=[ok_response(session_id="sess-1")], tmp_path=tmp_path,
            request_timing=RequestTimingCalculator(lambda engine: reader),
        )
        pipeline.handle(make_ctx())
        stages = deps["audit"].records[-1]["stage_sec"]
        names = [name for name in stages if name != "total_sec"]
        assert names == [
            "turn_basis", "session_resolve", "mcp_select",
            "request_build", "retrieval", "build_prompt", "compose", "launch_prep",
            "engine", "finish_review", "settle_session", "postprocess", "post_prep", "origin_check",
            "post", "pre_record",
        ]
        assert stages["total_sec"] == pytest.approx(sum(stages[n] for n in names), abs=0.01)

    def test_silence_rerun_is_its_own_stage_not_settle_session(self, tmp_path: Path) -> None:
        reader = _FixedReader()
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="[[침묵]]", session_id="sess-1"), ok_response(body="네", session_id="sess-1")],
            tmp_path=tmp_path, request_timing=RequestTimingCalculator(lambda engine: reader),
        )
        pipeline.handle(make_ctx())
        stages = deps["audit"].records[-1]["stage_sec"]
        names = [name for name in stages if name != "total_sec"]
        assert names.index("settle_session") + 1 == names.index("silence_rerun")

    def test_no_calculator_means_no_stage_field(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx())
        assert "stage_sec" not in deps["audit"].records[-1]


class Test_pipeline_stage_spans:
    def test_posted_turn_hands_start_and_stages_to_the_publisher(self, tmp_path: Path) -> None:
        calls: list[tuple[str, float, dict]] = []

        class _Publisher:
            def publish(self, channel: str, ts: str, start: float, stages: dict) -> None:
                calls.append((turn_trace_id(channel, ts, start), start, dict(stages)))

        reader = _FixedReader()
        pipeline, deps = build_pipeline(
            responses=[ok_response(session_id="sess-1")], tmp_path=tmp_path,
            request_timing=RequestTimingCalculator(lambda engine: reader),
        )
        pipeline._stage_spans = _Publisher()
        pipeline.handle(make_ctx())
        assert len(calls) == 1
        assert calls[0][2] == deps["audit"].records[-1]["stage_sec"]
        assert calls[0][1] > 0
        env = deps["runner"].calls[0].engine_env
        assert env["SCA_LANGFUSE_TRACE_ID"] == calls[0][0]

    def test_no_publisher_is_the_default(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx())
        assert deps["audit"].records
        assert "SCA_LANGFUSE_TRACE_ID" not in deps["runner"].calls[0].engine_env
