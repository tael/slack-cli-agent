"""Report text built from per-worker usage: the worker table and the data-source note."""

from __future__ import annotations

from collections.abc import Sequence

from ..render.table import as_table
from .worker_usage import WorkerRun


def format_workers(workers: Sequence[WorkerRun]) -> str:
    """One row per worker with its own duration, tool count against its cap, and longest tool."""
    if not workers:
        return ""
    rows = [
        (
            run.agent_type or "-", run.model or "-", f"{run.duration_sec:.1f}초", _tools_cell(run),
            f"{run.longest_tool.brief} ({run.longest_tool.sec:.1f}초)" if run.longest_tool else "-",
        )
        for run in workers
    ]
    return "\n".join([
        "*작업자별 소요*",
        "",
        as_table(rows, head=("작업자", "모델", "소요", "도구", "가장 긴 도구")),
        "",
        "작업자가 돌려준 사용량 기록 기준입니다. 겹쳐 돌린 작업자의 소요는 더해도 경과 시간이 되지 않습니다.",
    ])


def _tools_cell(run: WorkerRun) -> str:
    cell = f"{run.tool_uses}회" if run.tool_cap is None else f"{run.tool_uses}/{run.tool_cap}회"
    return cell + (" 상한 도달" if run.hit_tool_cap else "")


def format_trace_note(unavailable: str) -> str:
    return f"랭퓨즈 트레이스를 쓰지 못했습니다: {unavailable}." if unavailable else ""
