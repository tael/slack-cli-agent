"""Three-line verdict at the top of the slow-request report, derived from the report's own data."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .worker_report import critical_path_sec, overlap_groups

if TYPE_CHECKING:
    from .slow_report import ElapsedDiagnosis, SlowRequestMeta, TimeBreakdown, TurnSignals

#: A worker chain must take at least this share of the request to be named the bottleneck.
_WORKER_SHARE = 0.3

#: A time share must reach this percent to be named the bottleneck.
_SHARE_PCT = 30.0


@dataclass(frozen=True)
class SummaryLines:
    bottleneck: str
    owner_action: str
    recommendation: str

    def render(self) -> str:
        return "\n".join((self.bottleneck, self.owner_action, self.recommendation))


@dataclass(frozen=True)
class _Finding:
    """A cause the owner can act on: what to do, and the concrete recommendation."""

    owner_task: str
    recommendation: str


def summarize(
    meta: SlowRequestMeta,
    diagnosis: ElapsedDiagnosis,
    breakdown: TimeBreakdown | None,
    signals: TurnSignals | None,
) -> SummaryLines:
    if diagnosis.idle_gap_sec > 0:
        share = _pct(diagnosis.idle_gap_sec, meta.elapsed_wall)
        return SummaryLines(
            bottleneck=f"병목: 없음, 시계만 돈 공백 {diagnosis.idle_gap_sec:.0f}초(전체 {share:.0f}%)",
            owner_action="오너 조치: 불필요, 처리 지연이 아님",
            recommendation="추천: 조치 없음",
        )
    findings = _findings(breakdown, signals)
    if findings:
        extra = f" 외 {len(findings) - 1}건" if len(findings) > 1 else ""
        owner = f"오너 조치: 필요, {findings[0].owner_task}{extra}"
        recommendation = f"추천: {findings[0].recommendation}"
    else:
        owner = "오너 조치: 불필요, 구성 결함 신호 없음"
        recommendation = "추천: 조치 없음"
    return SummaryLines(_bottleneck(meta, breakdown, signals), owner, recommendation)


def _pct(part: float, whole: float) -> float:
    return min(100.0, 100 * part / whole) if whole > 0 else 0.0


def _bottleneck(meta: SlowRequestMeta, breakdown: TimeBreakdown | None, signals: TurnSignals | None) -> str:
    workers = signals.workers if signals is not None else ()
    if workers and meta.elapsed_wall > 0:
        path_sec = critical_path_sec(workers)
        if path_sec / meta.elapsed_wall >= _WORKER_SHARE:
            groups = overlap_groups(workers)
            if len(groups) == 1:
                longest = groups[0].longest
                label = f"작업자 {longest.agent_type or '이름 없음'}"
            else:
                label = f"작업자 {len(workers)}건 순차"
            return f"병목: {label} {path_sec:.0f}초(전체 {_pct(path_sec, meta.elapsed_wall):.0f}%)"
    if breakdown is None:
        return "병목: 판정 불가, 세션 기록 없음"
    total = breakdown.total_span
    shares: list[tuple[str, float]] = []
    if breakdown.splits_tool_time:
        shares.append(("도구 실행", breakdown.tool_sec))
    if breakdown.reports_output_tokens:
        shares += [("출력 토큰 생성", breakdown.think_sec), ("토큰으로 설명 안 되는 대기", breakdown.wait_sec)]
    else:
        shares.append(("엔진 처리", breakdown.think_sec + breakdown.wait_sec))
    shares.append(("재시도로 버린 시간", breakdown.retry_sec))
    label, sec = max(shares, key=lambda share: share[1])
    pct = _pct(sec, total)
    if pct >= _SHARE_PCT:
        return f"병목: {label} {sec:.0f}초(전체 {pct:.0f}%)"
    return f"병목: 단일 구간 없음, 최대 {label} {sec:.0f}초(전체 {pct:.0f}%)"


def _findings(breakdown: TimeBreakdown | None, signals: TurnSignals | None) -> list[_Finding]:
    found: list[_Finding] = []
    if signals is not None:
        if signals.missing_agents:
            names = ", ".join(signals.missing_agents)
            found.append(_Finding(
                f"미등록 작업자 {names} 등록",
                f"{names} 를 프로필 agents 에 등록하거나 안내 지침에서 뺌",
            ))
        if signals.stop_blocks:
            found.append(_Finding(
                f"마감 검수 차단 {signals.stop_blocks}회 원인 수정",
                "첫 답에서 미루기 표현과 미조회 단정을 뺌",
            ))
        found += _worker_findings(signals)
    if breakdown is not None and 100 * breakdown.retry_sec / breakdown.total_span > _SHARE_PCT:
        found.append(_Finding(
            "재시도 구간의 연결 상태 확인",
            "같은 시각 다른 요청의 재시도 여부를 대조(effort 변경으로는 줄지 않음)",
        ))
    return found


def _worker_findings(signals: TurnSignals) -> list[_Finding]:
    found: list[_Finding] = []
    capped = sorted({run.agent_type or "작업자" for run in signals.workers if run.hit_tool_cap})
    if capped:
        found.append(_Finding(
            f"작업자 {', '.join(capped)} 도구 상한 검토",
            "위임 범위를 줄이거나 작업자 지시문의 상한을 조정",
        ))
    if any(run.budget_blocks for run in signals.workers):
        found.append(_Finding("턴 시간 예산 초과 해소", "한 턴에 맡긴 일의 양을 줄이거나 나눔"))
    if any(run.check_wait_sec >= 30.0 for run in signals.workers):
        found.append(_Finding("작업자의 PR 체크 대기 수정", "PR 체크를 백그라운드로 돌리고 WATCH 로 마무리"))
    return found
