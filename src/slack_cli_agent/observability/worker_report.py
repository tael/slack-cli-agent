"""Report text built from per-worker usage: the worker table and the data-source note."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from ..render.table import as_table
from .worker_usage import WorkerRun


@dataclass(frozen=True)
class OverlapGroup:
    """Workers whose run intervals overlap; the longest one sets how long the group took."""

    workers: tuple[WorkerRun, ...]

    @property
    def longest(self) -> WorkerRun:
        return max(self.workers, key=lambda run: run.duration_sec)

    @property
    def span_sec(self) -> float:
        return max(run.end_ts for run in self.workers) - min(run.start_ts for run in self.workers)


def overlap_groups(workers: Sequence[WorkerRun]) -> tuple[OverlapGroup, ...]:
    """Splits workers into groups that ran side by side, in time order."""
    groups: list[list[WorkerRun]] = []
    group_end = 0.0
    for run in sorted(workers, key=lambda item: item.start_ts):
        if groups and run.start_ts < group_end:
            groups[-1].append(run)
            group_end = max(group_end, run.end_ts)
        else:
            groups.append([run])
            group_end = run.end_ts
    return tuple(OverlapGroup(tuple(group)) for group in groups)


def critical_path_sec(workers: Sequence[WorkerRun]) -> float:
    return sum(group.longest.duration_sec for group in overlap_groups(workers))


def _label(run: WorkerRun) -> str:
    return run.agent_type or "작업자"


def worker_models_cell(workers: Sequence[WorkerRun]) -> str:
    counts = Counter(run.model or "?" for run in workers)
    return ", ".join(f"{model} {count}건" for model, count in counts.most_common())


def model_cell(model: str, actual: str | None, effort: str, workers: Sequence[WorkerRun]) -> str:
    """Main model and effort. A model the workers ran on is theirs, not the main thread's actual."""
    shown = model
    if actual and actual != model and actual not in {run.model for run in workers}:
        shown = f"{model} (실제 {actual})"
    return f"{shown} / {effort or '?'}"


def format_workers(workers: Sequence[WorkerRun], *, with_table: bool = True) -> str:
    """Per-worker durations and the critical path through the overlap groups."""
    if not workers:
        return ""
    lines = ["*작업자별 소요*", ""]
    if with_table:
        rows = [
            (
                _label(run), run.model or "-", f"{run.duration_sec:.1f}초", _tools_cell(run),
                f"{run.longest_tool.brief} ({run.longest_tool.sec:.1f}초)" if run.longest_tool else "-",
            )
            for run in workers
        ]
        lines += [as_table(rows, head=("작업자", "모델", "소요", "도구", "가장 긴 도구")), ""]
    total = sum(run.duration_sec for run in workers)
    groups = overlap_groups(workers)
    lines.append(
        f"- 작업자 {len(workers)}건의 소요를 더하면 {total:.1f}초이지만, 겹쳐 돌린 몫이 있어 경과 시간이 아닙니다"
    )
    for number, group in enumerate(groups, 1):
        longest = group.longest
        tail = f", 구간 {group.span_sec:.1f}초" if len(group.workers) > 1 else ""
        lines.append(
            f"- 묶음 {number}: {len(group.workers)}건 {'동시' if len(group.workers) > 1 else '단독'}, "
            f"최장 {_label(longest)} {longest.duration_sec:.1f}초{tail}"
        )
    lines.append(f"- 임계 경로(묶음별 최장 작업자의 합) {critical_path_sec(workers):.1f}초")
    return "\n".join(lines)


def _tools_cell(run: WorkerRun) -> str:
    cell = f"{run.tool_uses}회" if run.tool_cap is None else f"{run.tool_uses}/{run.tool_cap}회"
    return cell + (" 상한 도달" if run.hit_tool_cap else "")


def format_trace_note(unavailable: str) -> str:
    return f"랭퓨즈 트레이스를 쓰지 못했습니다: {unavailable}." if unavailable else ""
