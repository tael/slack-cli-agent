"""Ranks what cost the bot the most time lately and files the top cause as an issue.

    tools/improvement_rank.py --state-dir DIR                 # print the ranking
    tools/improvement_rank.py --state-dir DIR --file-issue    # also file the top cause, once per KST day
    tools/improvement_rank.py --state-dir DIR --record CAUSE --status merged|rejected --pr N --note TEXT

Reads the guard log and the turn audit; the issue manager daemon turns the issue into a pull request.
The ledger (<state dir>/improvement-ledger.jsonl) keeps every filed, merged and rejected cause, so
the next run does not propose it again, and gives the before/after counts of each merged fix.
The repository is public: issues carry only cause codes, counts and seconds, never log text.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from guard_fire_tally import parse_time, read_jsonl

from slack_cli_agent.core.timezones import KST

REPO = "tael/slack-cli-agent"
LEDGER = "improvement-ledger.jsonl"
DAY = 86400
WEEK = 7 * DAY
#: Causes are ordered by recent loss, so one fixed days ago does not stay on top.
RECENT = 2 * DAY
SLOW_SEC = 300
#: Used when no turn in the window has both an elapsed time and a round trip count.
FALLBACK_ROUND_TRIP_SEC = 10.0
#: A merged fix is measured for this long before its cause may be filed again.
MEASURE_SEC = WEEK
#: A filed issue that led to no ledger entry may be filed again after this long.
FILED_HOLD_SEC = WEEK
#: Loosening these is the owner's call, so their causes are shown but never filed.
OWNER_ONLY = re.compile(r"credential|payment|secret|profile_edit|restart|protected|approved_without_step")
_CODE = re.compile(r"[a-z][a-z0-9_]{1,39}")

AUTO = "auto"
OWNER = "owner"


@dataclass(frozen=True)
class Event:
    cause: str
    at: float
    #: Seconds lost; None means one model round trip.
    cost: float | None


@dataclass(frozen=True)
class Candidate:
    cause: str
    week: int
    day: int
    recent_loss: float
    week_loss: float
    route: str


def code(value: object) -> str:
    text = str(value or "")
    return text if _CODE.fullmatch(text) else "other"


def round_trip_sec(turns: Iterable[Mapping[str, Any]]) -> float:
    """Median seconds per model round trip: what one refused call costs at least."""
    found = [
        float(t["elapsed"]) / t["tool_round_trips"]
        for t in turns
        if t.get("elapsed") and isinstance(t.get("tool_round_trips"), int) and t["tool_round_trips"] > 0
    ]
    return statistics.median(found) if found else FALLBACK_ROUND_TRIP_SEC


def slow_cause(turn: Mapping[str, Any]) -> str:
    """The largest measured share of a slow turn."""
    parts = turn.get("time_breakdown")
    known = {k: parts[k] for k in ("subagent_sec", "model_api_sec", "tool_sec") if parts.get(k)} if isinstance(
        parts, dict) else {}
    top = max(known, key=lambda k: known[k]).removesuffix("_sec") if known else "unknown"
    return f"slow_turn/{top}"


def load_events(state: Path) -> tuple[list[Event], float]:
    events: list[Event] = []
    guard_log, audit = state / "pretool-guards.jsonl", state / "audit.jsonl"
    for row in read_jsonl(guard_log) if guard_log.is_file() else ():
        at = parse_time(row.get("time"))
        if at is not None and row.get("decision") == "deny":
            events.append(Event(f"{code(row.get('guard'))}/{code(row.get('rule_id'))}", at, None))
    turns = []
    for row in read_jsonl(audit) if audit.is_file() else ():
        at = parse_time(row.get("at"))
        if at is None or row.get("kind") != "request":
            continue
        turns.append(row)
        elapsed = float(row.get("elapsed") or 0)
        if elapsed > SLOW_SEC:
            events.append(Event(slow_cause(row), at, elapsed - SLOW_SEC))
    return events, round_trip_sec(turns)


def rank(events: Iterable[Event], trip: float, now: float) -> list[Candidate]:
    grouped: dict[str, list[Event]] = defaultdict(list)
    for event in events:
        if now - WEEK < event.at <= now:
            grouped[event.cause].append(event)

    def loss(items: Iterable[Event]) -> float:
        return sum(trip if e.cost is None else e.cost for e in items)

    found = [
        Candidate(
            cause, len(items), sum(e.at > now - DAY for e in items),
            loss(e for e in items if e.at > now - RECENT), loss(items),
            OWNER if OWNER_ONLY.search(cause) else AUTO,
        )
        for cause, items in grouped.items()
    ]
    return sorted(found, key=lambda c: (-c.recent_loss, -c.week_loss, c.cause))


def read_ledger(state: Path) -> list[dict[str, Any]]:
    path = state / LEDGER
    return list(read_jsonl(path)) if path.is_file() else []


def append_ledger(state: Path, row: Mapping[str, Any]) -> None:
    with (state / LEDGER).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def held(cause: str, ledger: Iterable[Mapping[str, Any]], now: float) -> str:
    """Why this cause is not filed now, or an empty string. The latest entry decides."""
    last = next((r for r in reversed(list(ledger)) if r.get("cause") == cause), None)
    if last is None:
        return ""
    age = now - float(last.get("at") or 0)
    if last.get("status") == "rejected":
        return "rejected"
    if last.get("status") == "merged" and age < MEASURE_SEC:
        return "measuring"
    if last.get("status") == "filed" and age < FILED_HOLD_SEC:
        return "filed"
    return ""


def effect(cause: str, merged_at: float, events: Iterable[Event], now: float) -> dict[str, dict[str, int] | None]:
    """Counts in equal windows before and after a merge; None until the window after it has passed."""
    times = [e.at for e in events if e.cause == cause]
    return {
        name: {
            "before": sum(merged_at - span < t <= merged_at for t in times),
            "after": sum(merged_at < t <= merged_at + span for t in times),
        } if now >= merged_at + span else None
        for name, span in (("24h", DAY), ("7d", WEEK))
    }


def pick(ranked: Iterable[Candidate], ledger: Sequence[Mapping[str, Any]], now: float) -> Candidate | None:
    return next(
        (c for c in ranked if c.route == AUTO and c.recent_loss > 0 and not held(c.cause, ledger, now)), None)


def filed_today(ledger: Iterable[Mapping[str, Any]], now: float) -> bool:
    today = datetime.fromtimestamp(now, KST).date()
    return any(
        r.get("status") == "filed" and datetime.fromtimestamp(float(r["at"]), KST).date() == today for r in ledger)


def issue_body(top: Candidate) -> str:
    return "\n".join([
        "## 목적",
        f"최근 48시간에 시간을 가장 많이 잃은 원인 `{top.cause}` 를 줄인다. 상위 이슈 #1156.",
        "",
        "## 성공 기준 (DoD)",
        "- [ ] 원인을 기록으로 확인하고 결함·오탐·정상 동작 중 하나로 판정해 댓글에 남김",
        "- [ ] 결함이나 오탐이면 재현 시험이 수정 전 실패하고 수정 후 통과하며, 막아야 할 호출은 계속 거부됨",
        "- [ ] 정상 동작이면 고치지 않은 이유를 댓글에 남기고 종결",
        "",
        "## 예상 범위",
        "이 원인의 최소 수정. 금지 규칙 추가보다 불필요한 거부와 대기 제거를 먼저 검토한다.",
        "평가 도구, 순위 도구, 보안·결제 가드 변경은 제외",
        "",
        "## 관측",
        f"- 7일 {top.week}건, 24시간 {top.day}건",
        f"- 추정 손실: 48시간 {top.recent_loss:.0f}초, 7일 {top.week_loss:.0f}초",
        "",
        "등록: 개선 후보 순위(매일 자동 실행)",
    ])


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args, "-R", REPO], capture_output=True, text=True, timeout=60, check=True).stdout


def file_issue(top: Candidate, labels: str, run: Callable[..., str] = gh) -> str:
    title = f"개선 후보: {top.cause}"
    found = json.loads(run("issue", "list", "--state", "open", "--limit", "1000", "--json", "number,title"))
    number = next((str(i["number"]) for i in found if i["title"] == title), None)
    if number is None:
        url = run("issue", "create", "--title", title, "--body", issue_body(top), "--label", labels)
        number = url.strip().rsplit("/", 1)[-1]
    return number


def render(ranked: Sequence[Candidate], ledger: Sequence[Mapping[str, Any]], events: Sequence[Event],
           trip: float, now: float, top: int) -> str:
    lines = [
        f"Loss per refused call: {trip:.1f}s (median round trip)", "",
        "| cause | 7d | 24h | loss 48h (s) | loss 7d (s) | route | held |", "|---|---|---|---|---|---|---|",
    ]
    lines += [
        f"| {c.cause} | {c.week} | {c.day} | {c.recent_loss:.0f} | {c.week_loss:.0f} | {c.route} "
        f"| {held(c.cause, ledger, now) or '-'} |"
        for c in ranked[:top]
    ]
    for row in ledger:
        if row.get("status") == "merged":
            result = json.dumps(effect(str(row["cause"]), float(row["at"]), events, now))
            lines.append(f"PR #{row.get('pr')} {row['cause']}: {result}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--file-issue", action="store_true")
    parser.add_argument("--labels", default="status:triage,P2")
    parser.add_argument("--record", metavar="CAUSE")
    parser.add_argument("--status", choices=("merged", "rejected"))
    parser.add_argument("--pr", type=int)
    parser.add_argument("--note", default="")
    args = parser.parse_args(argv)
    now = time.time()
    if args.record:
        if not args.status:
            parser.error("--record needs --status")
        append_ledger(args.state_dir, {
            "cause": args.record, "status": args.status, "at": now, "pr": args.pr, "note": args.note})
        return 0
    events, trip = load_events(args.state_dir)
    ledger = read_ledger(args.state_dir)
    ranked = rank(events, trip, now)
    print(render(ranked, ledger, events, trip, now, args.top))
    if args.file_issue and not filed_today(ledger, now):
        top = pick(ranked, ledger, now)
        if top is None:
            print("nothing to file")
            return 0
        number = file_issue(top, args.labels)
        append_ledger(args.state_dir, {
            "cause": top.cause, "status": "filed", "at": now, "issue": int(number),
            "week": top.week, "day": top.day, "recent_loss": round(top.recent_loss)})
        print(f"filed #{number} {top.cause}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
