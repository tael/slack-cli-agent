"""Tests for per-worker usage read from a session transcript and the worker files beside it."""

from __future__ import annotations

import json
from pathlib import Path

from slack_cli_agent.observability.langfuse_trace import LangfuseTraceReader
from slack_cli_agent.observability.worker_report import format_trace_note, format_workers
from slack_cli_agent.observability.worker_usage import (
    ToolCapResolver,
    read_worker_runs,
    tool_cap_from_prompt,
)

SINCE = 1_700_000_000.0


def _iso(offset: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(SINCE + offset, UTC).isoformat().replace("+00:00", "Z")


def _write_lines(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")


def _result_line(offset: float, agent_id: str, agent_type: str, duration_ms: int, tool_uses: int) -> dict:
    return {
        "type": "user", "timestamp": _iso(offset),
        "toolUseResult": {
            "status": "completed", "agentId": agent_id, "agentType": agent_type,
            "resolvedModel": "model-w", "totalDurationMs": duration_ms, "totalToolUseCount": tool_uses,
            "usage": {"output_tokens": 123},
        },
    }


def _tool_lines(base: float, duration: float, *, guard: bool = False) -> list[dict]:
    result: dict = {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}
    if guard:
        result.update(is_error=True, content="이 턴은 남은 시간이 없다\n[가드: turn_budget]")
    return [
        {"timestamp": _iso(base), "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "git push origin branch"}},
        ]}},
        {"timestamp": _iso(base + duration), "message": {"content": [result]}},
    ]


def _session(tmp_path: Path) -> Path:
    transcript = tmp_path / "sess.jsonl"
    _write_lines(transcript, [
        _result_line(100, "aaa", "coder", 90_000, 40),
        _result_line(60, "bbb", "handoff", 30_000, 3),
        _result_line(5000, "late", "coder", 1_000, 1),
    ])
    _write_lines(tmp_path / "sess" / "subagents" / "agent-aaa.jsonl", _tool_lines(20, 70, guard=True))
    return transcript


class TestReadWorkerRuns:
    def test_reads_usage_and_orders_by_start(self, tmp_path):
        runs = read_worker_runs(_session(tmp_path), SINCE, SINCE + 200)
        assert [run.agent_id for run in runs] == ["aaa", "bbb"]
        coder = runs[0]
        assert (coder.duration_sec, coder.tool_uses, coder.output_tokens, coder.model) == (90.0, 40, 123, "model-w")
        assert coder.start_ts == SINCE + 10

    def test_longest_tool_and_guard_blocks_come_from_worker_file(self, tmp_path):
        coder = read_worker_runs(_session(tmp_path), SINCE, SINCE + 200)[0]
        assert coder.longest_tool is not None
        assert (coder.longest_tool.name, coder.longest_tool.sec) == ("Bash", 70.0)
        assert coder.longest_tool.brief == "Bash git push origin branch"
        assert coder.budget_blocks == 1

    def test_worker_without_file_has_no_detail(self, tmp_path):
        handoff = read_worker_runs(_session(tmp_path), SINCE, SINCE + 200)[1]
        assert handoff.longest_tool is None
        assert handoff.budget_blocks == 0

    def test_cap_reached_only_when_known(self, tmp_path):
        transcript = _session(tmp_path)
        runs = read_worker_runs(transcript, SINCE, SINCE + 200, lambda name: 40 if name == "coder" else None)
        assert runs[0].hit_tool_cap is True
        assert runs[1].tool_cap is None and runs[1].hit_tool_cap is False

    def test_missing_transcript_is_empty(self, tmp_path):
        assert read_worker_runs(tmp_path / "none.jsonl", SINCE, SINCE + 10) == ()


class TestToolCap:
    def test_parses_cap_line(self):
        assert tool_cap_from_prompt("## 상한\n\n- 도구 호출은 40회 이내, 경과 시간은 10분 이내") == 40
        assert tool_cap_from_prompt("no cap here") is None

    def test_packaged_default_and_bot_copy(self, tmp_path):
        assert ToolCapResolver()("coder") == 40
        assert ToolCapResolver()("nonexistent") is None
        (tmp_path / "coder.md").write_text("- 도구 호출은 20회 이내", encoding="utf-8")
        assert ToolCapResolver(tmp_path)("coder") == 20
        assert ToolCapResolver(tmp_path)("handoff") == 20
        assert ToolCapResolver(tmp_path)("../coder") is None


class TestReport:
    def test_table_marks_cap_and_longest_tool(self, tmp_path):
        runs = read_worker_runs(_session(tmp_path), SINCE, SINCE + 200, lambda name: 40 if name == "coder" else None)
        text = format_workers(runs)
        assert "40/40회 상한 도달" in text
        assert "Bash git push origin branch (70.0초)" in text
        assert format_workers(()) == ""

    def test_disabled_langfuse_gives_reason(self):
        lookup = LangfuseTraceReader(enabled=False).lookup("s", 0.0, 1.0)
        assert lookup.trace is None and "꺼져" in lookup.unavailable
        assert "꺼져" in format_trace_note(lookup.unavailable)
        assert format_trace_note("") == ""

    def test_failed_command_gives_reason(self):
        reader = LangfuseTraceReader(enabled=True, command=("false", "-q"))
        lookup = reader.lookup("s", 0.0, 1.0)
        assert lookup.trace is None and "종료 코드" in lookup.unavailable


class TestRunsOfReader:
    class _Reader:
        def __init__(self, path: Path) -> None:
            self._path = path

        def transcript_path(self, session_id: str) -> Path:
            return self._path

    def test_unknown_start_reads_nothing(self, tmp_path):
        from slack_cli_agent.observability.worker_usage import read_worker_runs_of

        reader = self._Reader(_session(tmp_path))
        assert read_worker_runs_of(reader, "s", None, 200.0, None) == ()
        assert len(read_worker_runs_of(reader, "s", SINCE, 200.0, None)) == 2


def _run(agent_type: str, start: float, duration: float, model: str = "m-w"):
    from slack_cli_agent.observability.worker_usage import WorkerRun

    return WorkerRun(
        agent_id=agent_type + str(start), agent_type=agent_type, model=model, duration_sec=duration,
        end_ts=SINCE + start + duration, tool_uses=1, output_tokens=1,
    )


class TestCriticalPath:
    def test_overlapping_workers_form_one_group_with_the_longest_as_its_length(self):
        from slack_cli_agent.observability.worker_report import critical_path_sec, overlap_groups

        runs = [_run("coder", 0, 100), _run("analyst", 10, 30), _run("handoff", 150, 20)]
        groups = overlap_groups(runs)
        assert [len(group.workers) for group in groups] == [2, 1]
        assert groups[0].longest.agent_type == "coder"
        assert critical_path_sec(runs) == 120.0

    def test_report_lists_groups_and_critical_path_without_the_summed_total(self):
        runs = [_run("coder", 0, 100), _run("analyst", 10, 30), _run("handoff", 150, 20)]
        text = format_workers(runs, with_table=False)
        assert "더하면" not in text and "경과 시간이 아닙니다" not in text
        assert "묶음 1: 2건 동시, 최장 coder 100.0초, 구간 100.0초" in text
        assert "묶음 2: 1건 단독, 최장 handoff 20.0초" in text
        assert "임계 경로(묶음별 최장 작업자의 합) 120.0초" in text
        assert "| 작업자 |" not in text


class TestModelCells:
    def test_worker_model_is_not_the_main_actual(self):
        from slack_cli_agent.observability.worker_report import model_cell, worker_models_cell

        runs = [_run("coder", 0, 1, "sonnet"), _run("probe", 0, 1, "haiku"), _run("vault", 0, 1, "sonnet")]
        assert model_cell("opus", "sonnet", "high", runs) == "opus / high"
        assert model_cell("opus", "opus-x", "high", runs) == "opus (실제 opus-x) / high"
        assert model_cell("opus", None, "", []) == "opus / ?"
        assert worker_models_cell(runs) == "sonnet 2건, haiku 1건"


class TestFormatterWithWorkers:
    def test_detail_shows_critical_path_and_summary_splits_models(self):
        from slack_cli_agent.observability.slow_report import (
            ElapsedDiagnostician,
            SlowReportFormatter,
            SlowRequestMeta,
            TurnSignals,
        )

        meta = SlowRequestMeta(
            elapsed_wall=300.0, mono_elapsed=300.0, started=SINCE, model="opus", model_actual="sonnet",
            effort="high", num_turns=3, reason=None, session_id="abcdefghij", resume=False, channel="C",
            channel_name="ch", text="t",
        )
        signals = TurnSignals(workers=(_run("coder", 0, 100, "sonnet"),))
        summary, detail = SlowReportFormatter(60.0).format(
            meta, ElapsedDiagnostician(600.0).diagnose(300.0, 300.0), None, signals=signals,
        )
        assert "opus / high" in summary and "작업자 모델" in summary and "sonnet 1건" in summary
        assert "임계 경로" in detail


def _cause_run(agent_type: str, duration: float, **fields):
    from dataclasses import replace

    return replace(_run(agent_type, 0, duration), **fields)


class TestCauseLines:
    def test_no_signal_gives_no_lines(self):
        from slack_cli_agent.observability.worker_causes import worker_cause_lines, worker_remedy_lines

        runs = [_run("coder", 0, 10)]
        assert worker_cause_lines(runs, 800.0) == []
        assert worker_remedy_lines(runs) == []
        assert worker_cause_lines([], 800.0) == []

    def test_longest_worker_with_its_longest_tool(self):
        from slack_cli_agent.observability.worker_causes import worker_cause_lines
        from slack_cli_agent.observability.worker_usage import WorkerTool

        run = _cause_run("coder", 300, longest_tool=WorkerTool("Bash", "Bash pytest", 72.3))
        (line,) = worker_cause_lines([run, _run("probe", 0, 5)], 600.0)
        assert "coder 300.0초" in line and "50퍼센트" in line and "Bash pytest 72.3초" in line

    def test_cap_guard_and_check_wait_each_need_their_signal(self):
        from slack_cli_agent.observability.worker_causes import worker_cause_lines, worker_remedy_lines

        runs = [
            _cause_run("coder", 5, tool_uses=40, tool_cap=40),
            _cause_run("handoff", 5, budget_blocks=2, check_wait_sec=80.0),
            _cause_run("probe", 5, tool_uses=3, tool_cap=20, check_wait_sec=5.0),
        ]
        text = "\n".join(worker_cause_lines(runs, 1000.0))
        assert "coder 가 도구 상한 40회" in text
        assert "handoff 가 턴 시간 예산 가드에 도구 호출 2회" in text
        assert "handoff 가 PR 체크를 80.0초" in text
        assert "probe" not in text
        assert len(worker_remedy_lines(runs)) == 3


class TestWorkerFileSignals:
    def test_check_wait_is_read_from_the_command(self, tmp_path):
        transcript = tmp_path / "sess.jsonl"
        _write_lines(transcript, [_result_line(100, "ccc", "handoff", 90_000, 2)])
        rows = _tool_lines(10, 80)
        rows[0]["message"]["content"][0]["input"]["command"] = "cd /x && gh pr checks 12 --watch"
        _write_lines(tmp_path / "sess" / "subagents" / "agent-ccc.jsonl", rows)
        (run,) = read_worker_runs(transcript, SINCE, SINCE + 200)
        assert run.check_wait_sec == 80.0
