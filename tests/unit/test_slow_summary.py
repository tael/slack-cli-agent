"""The three-line verdict at the top of the slow-request report."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from slack_cli_agent.observability.slow_report import (
    ElapsedDiagnostician,
    SlowReportFormatter,
    SlowRequestMeta,
    TimeBreakdown,
    TurnSignals,
)
from slack_cli_agent.observability.slow_summary import summarize
from slack_cli_agent.observability.worker_usage import WorkerRun


def _meta(elapsed: float = 400.0) -> SlowRequestMeta:
    return SlowRequestMeta(
        elapsed_wall=elapsed, mono_elapsed=elapsed, started=0.0, model="m", model_actual=None,
        effort="high", num_turns=3, reason=None, session_id="session-1", resume=False,
        channel="C1", channel_name="chan", text="text",
    )


def _worker(agent: str, start: float, end: float, **fields: Any) -> WorkerRun:
    return WorkerRun(
        agent_id=f"{agent}-{start}", agent_type=agent, model="m", duration_sec=end - start,
        end_ts=end, tool_uses=3, output_tokens=1, **fields,
    )


def _lines(meta: SlowRequestMeta, breakdown: TimeBreakdown | None, signals: TurnSignals | None = None):
    diagnosis = ElapsedDiagnostician(30).diagnose(meta.elapsed_wall, meta.mono_elapsed)
    result = summarize(meta, diagnosis, breakdown, signals)
    return result.bottleneck, result.owner_action, result.recommendation


def _breakdown(
    tool_sec: float = 0.0, think_sec: float = 0.0, wait_sec: float = 0.0, retry_sec: float = 0.0,
) -> TimeBreakdown:
    total = tool_sec + think_sec + wait_sec + retry_sec
    return TimeBreakdown(
        start_ts=0.0, end_ts=total, tool_sec=tool_sec, think_sec=think_sec, wait_sec=wait_sec, retry_sec=retry_sec,
    )


def test_a_dominant_worker_is_the_bottleneck_with_its_share_of_the_request() -> None:
    signals = TurnSignals(workers=(_worker("coder", 10, 243),))
    bottleneck, owner, recommendation = _lines(_meta(400.0), _breakdown(tool_sec=250, wait_sec=150), signals)

    assert bottleneck == "병목: 작업자 coder 233초(전체 58%)"
    assert owner == "오너 조치: 불필요, 구성 결함 신호 없음"
    assert recommendation == "추천: 조치 없음"


def test_sequential_workers_are_summed_on_the_critical_path() -> None:
    signals = TurnSignals(workers=(_worker("a", 0, 100), _worker("b", 120, 220)))
    bottleneck, _, _ = _lines(_meta(400.0), _breakdown(tool_sec=300, wait_sec=100), signals)

    assert bottleneck == "병목: 작업자 2건 순차 200초(전체 50%)"


def test_overlapping_workers_count_the_longest_only() -> None:
    signals = TurnSignals(workers=(_worker("a", 0, 100), _worker("b", 10, 60)))
    bottleneck, _, _ = _lines(_meta(200.0), _breakdown(tool_sec=100, wait_sec=100), signals)

    assert bottleneck == "병목: 작업자 a 100초(전체 50%)"


def test_a_missing_worker_needs_the_owner_and_names_the_fix() -> None:
    signals = TurnSignals(missing_agents=("planner",))
    bottleneck, owner, recommendation = _lines(_meta(), _breakdown(wait_sec=300, tool_sec=100), signals)

    assert bottleneck == "병목: 토큰으로 설명 안 되는 대기 300초(전체 75%)"
    assert owner == "오너 조치: 필요, 미등록 작업자 planner 등록"
    assert recommendation == "추천: planner 를 프로필 agents 에 등록하거나 안내 지침에서 뺌"


def test_several_findings_show_the_first_and_count_the_rest() -> None:
    signals = TurnSignals(missing_agents=("planner",), stop_blocks=2)
    _, owner, _ = _lines(_meta(), _breakdown(wait_sec=400), signals)

    assert owner == "오너 조치: 필요, 미등록 작업자 planner 등록 외 1건"


def test_a_tool_capped_worker_asks_for_the_cap_review() -> None:
    signals = TurnSignals(workers=(_worker("coder", 0, 50, tool_cap=3),))
    _, owner, recommendation = _lines(_meta(), _breakdown(wait_sec=400), signals)

    assert owner == "오너 조치: 필요, 작업자 coder 도구 상한 검토"
    assert recommendation.startswith("추천: 위임 범위를 줄이거나")


def test_retry_dominant_time_points_at_the_connection() -> None:
    bottleneck, owner, _ = _lines(_meta(), _breakdown(retry_sec=300, wait_sec=100))

    assert bottleneck == "병목: 재시도로 버린 시간 300초(전체 75%)"
    assert owner == "오너 조치: 필요, 재시도 구간의 연결 상태 확인"


def test_an_idle_gap_is_not_a_processing_delay() -> None:
    meta = replace(_meta(1000.0), mono_elapsed=100.0)
    bottleneck, owner, recommendation = _lines(meta, _breakdown(wait_sec=100))

    assert bottleneck == "병목: 없음, 시계만 돈 공백 900초(전체 90%)"
    assert owner == "오너 조치: 불필요, 처리 지연이 아님"
    assert recommendation == "추천: 조치 없음"


def test_no_share_reaching_the_threshold_says_no_single_section() -> None:
    bottleneck, _, _ = _lines(_meta(), _breakdown(tool_sec=100, think_sec=100, wait_sec=100, retry_sec=100))

    assert bottleneck.startswith("병목: 단일 구간 없음, 최대 ")


def test_an_engine_without_split_records_reports_one_engine_row() -> None:
    breakdown = TimeBreakdown(
        start_ts=0.0, end_ts=100.0, tool_sec=0.0, think_sec=0.0, wait_sec=100.0,
        splits_tool_time=False, reports_output_tokens=False,
    )
    bottleneck, _, _ = _lines(_meta(), breakdown)

    assert bottleneck == "병목: 엔진 처리 100초(전체 100%)"


def test_without_a_session_record_the_bottleneck_is_undeterminable() -> None:
    bottleneck, _, _ = _lines(_meta(), None)

    assert bottleneck == "병목: 판정 불가, 세션 기록 없음"


def test_the_summary_message_opens_with_the_three_lines_and_keeps_tables_in_the_thread() -> None:
    meta = _meta()
    diagnosis = ElapsedDiagnostician(30).diagnose(meta.elapsed_wall, meta.mono_elapsed)
    summary, detail = SlowReportFormatter(40.0).format(meta, diagnosis, _breakdown(wait_sec=400))

    first = summary.splitlines()[:3]
    assert [line.split(":")[0] for line in first] == ["병목", "오너 조치", "추천"]
    assert summary.splitlines()[3] == ""
    assert "*시간 분해*" not in summary and "*시간 분해*" in detail
