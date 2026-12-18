"""Cause and remedy sentences drawn only from what the workers' records measured.

Each sentence needs its own signal: nothing is said about a cause the record
does not show, so a report with no signal has no cause lines.
"""

from __future__ import annotations

from collections.abc import Sequence

from .worker_usage import WorkerRun

#: A worker counts as a cause only when it took at least this share of the request.
_MIN_SHARE = 0.2

#: Tool waits shorter than this are not worth naming.
_MIN_TOOL_SEC = 10.0

#: A wait on PR checks shorter than this is not a cause.
_MIN_CHECK_WAIT_SEC = 30.0


def _label(run: WorkerRun) -> str:
    return run.agent_type or "작업자"


def worker_cause_lines(workers: Sequence[WorkerRun], elapsed_sec: float) -> list[str]:
    if not workers:
        return []
    lines: list[str] = []
    longest = max(workers, key=lambda run: run.duration_sec)
    if elapsed_sec > 0 and longest.duration_sec / elapsed_sec >= _MIN_SHARE:
        line = (
            f"- 가장 오래 돈 작업자는 {_label(longest)} {longest.duration_sec:.1f}초로 "
            f"요청 전체의 {100 * longest.duration_sec / elapsed_sec:.0f}퍼센트입니다."
        )
        tool = longest.longest_tool
        if tool is not None and tool.sec >= _MIN_TOOL_SEC:
            line += f" 그 안에서 가장 긴 도구는 {tool.brief} {tool.sec:.1f}초입니다."
        lines.append(line)
    for run in workers:
        if run.hit_tool_cap:
            lines.append(f"- {_label(run)} 가 도구 상한 {run.tool_cap}회에 닿았습니다({run.duration_sec:.1f}초).")
        if run.budget_blocks:
            lines.append(
                f"- {_label(run)} 가 턴 시간 예산 가드에 도구 호출 {run.budget_blocks}회를 거절당했습니다"
                f"({run.duration_sec:.1f}초)."
            )
        if run.check_wait_sec >= _MIN_CHECK_WAIT_SEC:
            lines.append(f"- {_label(run)} 가 PR 체크를 {run.check_wait_sec:.1f}초 기다렸습니다.")
    return lines


def worker_remedy_lines(workers: Sequence[WorkerRun]) -> list[str]:
    lines: list[str] = []
    capped = sorted({_label(run) for run in workers if run.hit_tool_cap})
    if capped:
        lines.append(
            f"- {', '.join(capped)} 가 도구 상한에 닿았습니다. 위임 범위를 줄이거나 작업자 지시문의 상한을 검토합니다."
        )
    if any(run.budget_blocks for run in workers):
        lines.append("- 턴 시간 예산이 작업자 도중에 바닥났습니다. 한 턴에 맡긴 일의 양을 줄이거나 나눕니다.")
    if any(run.check_wait_sec >= _MIN_CHECK_WAIT_SEC for run in workers):
        lines.append("- PR 체크 대기는 작업자가 붙잡지 않고 백그라운드로 돌린 뒤 WATCH 로 마무리합니다.")
    return lines
