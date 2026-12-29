"""Per-interval table of where a request's wall time went, read from the audit log.

Each request row carries time_breakdown (the handler's span up to the engine's
return), stage_sec (the handler's own stages) and e2e_sec (Slack message to
audit row). This prints p50 / p95 / mean per key over the rows that carry them,
so a short request's wall time can be added up from the intervals, and the
residual says how much of it no key covers.

Rows are taken from the last --days days, by default only successful requests;
--max-question-chars keeps short questions (the greeting kind).
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from slack_cli_agent.observability.e2e_timing import INTERVAL_KEYS

DAY_SEC = 86400
DEFAULT_DAYS = 7
LOG_ENV = "SCA_AUDIT_LOG"

#: (audit group, keys). Order is the order printed.
GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("e2e_sec", (*INTERVAL_KEYS, "total_sec", "residual_sec")),
    (
        "time_breakdown",
        (
            "pre_engine_sec", "startup_sec", "session_gate_sec", "model_api_sec", "tool_sec",
            "subagent_sec", "plan_sec", "mcp_sec", "hook_sec", "finish_review_sec",
            "completion_wait_sec", "exit_wait_sec", "terminate_sec", "other_sec", "unattributed_sec",
        ),
    ),
    (
        "stage_sec",
        (
            "turn_basis", "session_resolve", "mcp_select", "request_build", "warm_start", "retrieval", "build_prompt",
            "compose", "launch_prep", "engine", "finish_review", "settle_session", "silence_rerun",
            "postprocess", "post_prep", "origin_check", "tool_post_merge", "post", "pre_record",
        ),
    ),
)


def read_rows(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("kind") == "request":
            yield row


def select(
    rows: Iterable[Mapping[str, Any]], *, since: float, max_question_chars: int | None, only_ok: bool = True,
) -> list[Mapping[str, Any]]:
    kept = []
    for row in rows:
        if not isinstance(row.get("e2e_sec"), Mapping) or float(row.get("at") or 0.0) < since:
            continue
        if only_ok and not row.get("ok"):
            continue
        question = str(row.get("question") or "").strip()
        if max_question_chars is not None and not 0 < len(question) <= max_question_chars:
            continue
        kept.append(row)
    return kept


def percentile(values: Sequence[float], fraction: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def table(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    out = [f"requests: {len(rows)}", "group.key | n | p50 | p95 | mean (seconds)"]
    for group, keys in GROUPS:
        for key in keys:
            values = [
                float(value)
                for row in rows
                if isinstance(row.get(group), Mapping) and (value := row[group].get(key)) is not None
            ]
            if not values:
                continue
            out.append(
                f"{group}.{key} | {len(values)} | {percentile(values, 0.5):.2f} | "
                f"{percentile(values, 0.95):.2f} | {statistics.mean(values):.2f}"
            )
    elapsed = [float(row["elapsed"]) for row in rows if row.get("elapsed") is not None]
    if elapsed:
        out.append(f"elapsed | {len(elapsed)} | {percentile(elapsed, 0.5):.2f} | {percentile(elapsed, 0.95):.2f}")
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--log", type=Path, default=os.environ.get(LOG_ENV) or None, help=f"audit 기록 파일(생략 시 {LOG_ENV})",
    )
    parser.add_argument("--days", type=float, default=DEFAULT_DAYS)
    parser.add_argument("--max-question-chars", type=int, default=None)
    parser.add_argument("--include-failed", action="store_true")
    args = parser.parse_args(argv)
    if args.log is None:
        parser.error(f"audit 기록 파일을 --log 나 환경변수 {LOG_ENV} 로 준다")
    with args.log.open(encoding="utf-8") as handle:
        rows = select(
            read_rows(handle), since=time.time() - args.days * DAY_SEC,
            max_question_chars=args.max_question_chars, only_ok=not args.include_failed,
        )
    print("\n".join(table(rows)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
