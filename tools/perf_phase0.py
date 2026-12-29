"""Fixed latency benchmark read from one audit log. Reads only; sends nothing.

Each turn is grouped into the bins below, and SLO 1 and SLO 2 are judged on the
successful turns whose question is the fixed benchmark sentence. A log under a
"<state>-sim" directory is a sim population, any other log counts its DM turns
only, so one run never mixes the two.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from slack_cli_agent.core.timezones import KST

LOG_ENV = "SCA_AUDIT_LOG"
MIN_SAMPLES = 5
MISSING = "기록 없음"
SIM = "sim"
DM = "운영 DM"


@dataclass(frozen=True)
class Slo:
    name: str
    sentence: str
    target_sec: float


SLOS = (
    Slo("SLO1", "안녕?", 2.0),
    Slo(
        "SLO2",
        "서로 독립된 세 작업을 병렬로 처리해 답해줘. 1) GitHub 열린 Issue/PR 요약"
        " 2) #agent-bus 최근 소식 요약 3) 로컬 상태/설정 요약",
        30.0,
    ),
)

#: bin -> (audit group, keys) sources. A bin is missing when any of its groups is.
BINS: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "Pre-fetch": (
        ("stage_sec", ("turn_basis", "session_resolve", "mcp_select", "request_build", "warm_start", "retrieval")),
    ),
    "Prompt/Boot": (
        ("stage_sec", ("build_prompt", "compose", "launch_prep")),
        ("time_breakdown", ("startup_sec", "session_gate_sec")),
    ),
    "LLM": (("time_breakdown", ("model_api_sec",)),),
    "Tool": (("time_breakdown", ("tool_sec", "subagent_sec", "plan_sec", "mcp_sec")),),
    "Guard-retry": (
        ("time_breakdown", ("finish_review_sec", "hook_sec")),
        ("stage_sec", ("finish_review", "silence_rerun")),
    ),
    "Slack post": (("stage_sec", ("post",)),),
}
INTAKE_KEYS = ("receive_to_enqueue_sec", "enqueue_to_claim_sec")
#: label -> audit usage key. Turns whose engine did not report thinking tokens have no such key.
TOKENS = {
    "input": "input_tokens",
    "cached": "cache_read_tokens",
    "thinking": "thinking_tokens",
    "output": "output_tokens",
}
_LEADING_MENTIONS = re.compile(r"^(\s*<@[^>]+>)+")


def read_rows(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("kind") == "request":
            yield row


def _group(row: Mapping[str, Any], name: str) -> Mapping[str, Any] | None:
    value = row.get(name)
    if not isinstance(value, Mapping):
        return None
    # Without a transcript the engine time is unsplit, and its items read as zero.
    if name == "time_breakdown" and not value.get("transcript"):
        return None
    return value


def bin_ms(row: Mapping[str, Any], sources: Sequence[tuple[str, Sequence[str]]]) -> float | None:
    total = 0.0
    for name, keys in sources:
        group = _group(row, name)
        if group is None:
            return None
        # A stage that did not run is left out of the row, so absent keys add nothing.
        found = [float(group[key]) for key in keys if group.get(key) is not None]
        if not found and len(sources) == 1:
            return None
        total += sum(found)
    return total * 1000


def total_ms(row: Mapping[str, Any]) -> float | None:
    e2e = row.get("e2e_sec")
    value = e2e.get("total_sec") if isinstance(e2e, Mapping) else None
    return None if value is None else float(value) * 1000


def measure(row: Mapping[str, Any]) -> dict[str, float | None]:
    out = {name: bin_ms(row, sources) for name, sources in BINS.items()}
    total = total_ms(row)
    out["total"] = total
    out["미분류"] = None if total is None else total - sum(out[name] or 0.0 for name in BINS)
    e2e = row.get("e2e_sec")
    parts = [e2e.get(key) for key in INTAKE_KEYS] if isinstance(e2e, Mapping) else [None]
    out["수신→claim"] = None if None in parts else sum(float(part) for part in parts) * 1000
    usage = row.get("usage")
    usage = usage if isinstance(usage, Mapping) else {}
    unavailable = usage.get("unavailable") or ()
    for label, key in TOKENS.items():
        value = None if key in unavailable else usage.get(key)
        out[f"{label} tok"] = None if value is None else float(value)
    return out


def source_of(log: Path) -> str:
    return SIM if log.resolve().parent.name.endswith("-sim") else DM


def select(
    rows: Iterable[Mapping[str, Any]], *, since: float | None = None, until: float | None = None,
    channels: Sequence[str] = (),
) -> list[Mapping[str, Any]]:
    kept = []
    for row in rows:
        at = float(row.get("at") or 0.0)
        if (since is not None and at < since) or (until is not None and at >= until):
            continue
        if channels and row.get("channel") not in channels:
            continue
        kept.append(row)
    return kept


def judge(rows: Sequence[Mapping[str, Any]], slo: Slo, source: str) -> tuple[int, float | None, str]:
    """(samples, p50 seconds, verdict) over the rows that may count for the SLO."""
    values = [
        total / 1000
        for row in rows
        if row.get("ok")
        and (source == SIM or str(row.get("channel") or "").startswith("D"))
        and _LEADING_MENTIONS.sub("", str(row.get("question") or "")).strip() == slo.sentence
        and (total := total_ms(row)) is not None
    ]
    p50 = statistics.median(values) if values else None
    if len(values) < MIN_SAMPLES or p50 is None:
        return len(values), p50, "판정 불가(표본 부족)"
    return len(values), p50, "합격" if p50 <= slo.target_sec else "불합격"


def _cell(value: float | None) -> str:
    return MISSING if value is None else f"{value:.0f}"


def report(rows: Sequence[Mapping[str, Any]], source: str, limit: int) -> list[str]:
    measured = [(row, measure(row)) for row in rows]
    out = [f"모집단: {source}, 턴 {len(rows)}건 (구간은 ms)"]
    for slo in SLOS:
        count, p50, verdict = judge(rows, slo, source)
        shown = MISSING if p50 is None else f"{p50:.2f}초"
        out.append(f"{slo.name} 목표 p50 {slo.target_sec}초 | 표본 {count} | p50 {shown} | {verdict}")
    if not measured:
        return out
    out.append("")
    out.append("항목 | 기록 n | p50")
    for name in measured[0][1]:
        values = [item[name] for _, item in measured if item[name] is not None]
        out.append(f"{name} | {len(values)} | {_cell(statistics.median(values) if values else None)}")
    if limit > 0:
        out.append("")
        for row, item in measured[-limit:]:
            when = datetime.fromtimestamp(float(row.get("at") or 0.0), KST).strftime("%m-%d %H:%M:%S")
            cells = " | ".join(f"{name} {_cell(value)}" for name, value in item.items())
            out.append(f"{when} {row.get('channel')} | {cells}")
    return out


def _timestamp(text: str) -> float:
    moment = datetime.fromisoformat(text)
    return (moment if moment.tzinfo else moment.replace(tzinfo=KST)).timestamp()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--log", type=Path, default=os.environ.get(LOG_ENV) or None, help=f"audit 기록 파일(생략 시 {LOG_ENV})",
    )
    parser.add_argument("--since", type=_timestamp, help="시작 시각(ISO, 기본 KST), 포함")
    parser.add_argument("--until", type=_timestamp, help="끝 시각(ISO, 기본 KST), 제외")
    parser.add_argument("--channel", action="append", default=[], help="채널 ID, 여러 번 지정 가능")
    parser.add_argument("--turns", type=int, default=10, help="턴별로 출력할 최근 건수")
    args = parser.parse_args(argv)
    if args.log is None:
        parser.error(f"audit 기록 파일을 --log 나 환경변수 {LOG_ENV} 로 준다")
    with args.log.open(encoding="utf-8") as handle:
        rows = select(read_rows(handle), since=args.since, until=args.until, channels=args.channel)
    print("\n".join(report(rows, source_of(args.log), args.turns)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
