"""How much turns looked around before their first real action, from the audit log and the session transcripts.

    tools/turn_prep.py --state-dir DIR [--days 3 | --since TIME] [--until TIME]

Prints the median and the 90th percentile of the tool calls, model round trips and seconds before
the first action, for all turns and for those over 300 seconds. Turns that only looked things up
are a separate row. observability/prep_calls.py holds the definitions.
Only measures: nothing here refuses a call, and no input, path or text is printed.
"""

from __future__ import annotations

import argparse
import math
import statistics
import sys
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from guard_fire_tally import parse_time, read_jsonl

from slack_cli_agent.observability.prep_calls import Line, Prep, format_prep, measure_prep
from slack_cli_agent.observability.slow_tools import SLOW_TURN_SEC

DAY = 86400
PROJECTS = Path.home() / ".claude" / "projects"
#: The most round trips WORK_ORDER_NOTE asks for before the first action.
STEP_LIMIT = 5


def transcript(session: str, projects: Path) -> list[Line]:
    path = next(projects.glob(f"*/{session}.jsonl"), None) if session else None
    rows = read_jsonl(path) if path else ()
    return [(at, row) for row in rows if (at := parse_time(row.get("timestamp"))) is not None]


def measure(row: Mapping[str, Any], lines: Sequence[Line]) -> Prep | None:
    ended = parse_time(row.get("at")) or 0.0
    began = ended - float(row.get("elapsed") or 0)
    return measure_prep([line for line in lines if began <= line[0] <= ended], began, str(row.get("question") or ""))


def observation(row: Mapping[str, Any], projects: Path = PROJECTS) -> str:
    """One line for the audit issue; empty when the turn has no transcript or no tool call."""
    prep = measure(row, transcript(str(row.get("session_id") or ""), projects))
    return format_prep(prep) if prep else ""


def spread(values: Sequence[float]) -> str:
    ordered = sorted(values)
    return f"{statistics.median(ordered):.0f}/{ordered[math.ceil(0.9 * len(ordered)) - 1]:.0f}"


def report(name: str, preps: Sequence[Prep]) -> str:
    if not preps:
        return f"{name} : 0건"
    over = sum(prep.round_trips > STEP_LIMIT for prep in preps)
    return (
        f"{name} : {len(preps)}건, 중앙값/p90 도구 {spread([p.calls for p in preps])}회, "
        f"왕복 {spread([p.round_trips for p in preps])}회, {spread([p.sec for p in preps])}초, "
        f"왕복 {STEP_LIMIT}회 초과 {over}건({over / len(preps):.0%}), "
        f"중복 열람 {sum(p.repeated for p in preps)}회, 무관 탐색 {sum(p.unrelated for p in preps)}회")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--projects-dir", type=Path, default=PROJECTS)
    parser.add_argument("--days", type=float, default=3)
    parser.add_argument("--since", type=parse_time, help="KST start time, instead of --days")
    parser.add_argument("--until", type=parse_time, help="KST end time")
    args = parser.parse_args(argv)
    until = args.until or time.time()
    since = args.since or until - args.days * DAY
    by_session: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in read_jsonl(args.state_dir / "audit.jsonl"):
        if row.get("kind") == "request" and since <= (parse_time(row.get("at")) or 0) <= until:
            by_session[str(row.get("session_id") or "")].append(row)
    found: list[tuple[float, Prep]] = []
    missing = without_tools = 0
    for session, rows in by_session.items():
        lines = transcript(session, args.projects_dir)
        for row in rows:
            prep = measure(row, lines)
            if prep:
                found.append((float(row.get("elapsed") or 0), prep))
            elif lines:
                without_tools += 1
            else:
                missing += 1
    print(f"턴 {len(found) + without_tools + missing}건, 도구를 안 쓴 턴 {without_tools}건, 세션 기록 없음 {missing}건")
    for name, floor in (("전체", 0.0), (f"{SLOW_TURN_SEC:.0f}초 초과", SLOW_TURN_SEC)):
        chosen = [prep for elapsed, prep in found if elapsed > floor]
        print(report(f"{name}, 실질 행동 있음", [prep for prep in chosen if prep.acted]))
        print(report(f"{name}, 조회 턴", [prep for prep in chosen if not prep.acted]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
