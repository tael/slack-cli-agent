"""Ranks what cost the bot the most time lately and files the top cause as an issue.

    tools/improvement_rank.py --state-dir DIR                 # print the ranking
    tools/improvement_rank.py --state-dir DIR --file-issue    # also follow up earlier ones and file the top cause
    tools/improvement_rank.py --state-dir DIR --record CAUSE --status merged|rejected --pr N --note TEXT

Reads the guard log, the turn audit, the session transcripts and the owner correction labels
(improvement_signals.py); the issue manager daemon turns the issue into a pull request. With
--file-issue each run first labels new owner messages, which calls a model.
The ledger (<state dir>/improvement-ledger.jsonl) keeps every filed, merged and rejected cause, so
the next run does not propose it again. With --file-issue each run also records how closed issues
ended and the before/after counts of merged fixes, and files a revert issue for a fix that made its
cause worse.
A working rule over its daily limit is filed at once, whatever its rank (improvement_promote.py).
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
from improvement_promote import Breach, breaches, matches, promotable, promotion_body
from improvement_signals import (
    Event,
    caveat_events,
    conduct_events,
    correction_events,
    label_corrections,
    transcript_events,
)
from issue_closure import CLOSING_RULE

from slack_cli_agent.core.timezones import KST
from slack_cli_agent.observability.slow_tools import worked_sec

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
#: Both seven day windows of a fix, plus a day for a late run.
SIGNAL_HORIZON = 2 * WEEK + DAY
#: How many causes not adopted an issue lists.
NOT_ADOPTED_LIMIT = 20
#: Loosening these is the owner's call, so their causes are shown but never filed.
OWNER_ONLY = re.compile(r"credential|payment|secret|profile_edit|restart|protected|approved_without_step")
_CODE = re.compile(r"[a-z][a-z0-9_]{1,39}")
#: A fix made things worse when its cause, adjusted for traffic, grew by this many events and this many times.
WORSE_MIN_INCREASE = 5
WORSE_RATIO = 2.0
#: Ledger statuses that decide whether a cause may be filed; "measured" rows only report.
DECISIONS = frozenset({"filed", "merged", "kept", "rejected", "revert_filed"})
_PULLS_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { issue(number: $number) {
    state
    timelineItems(itemTypes: [CROSS_REFERENCED_EVENT], last: 100) { nodes { ... on CrossReferencedEvent {
      source { ... on PullRequest { number state mergedAt body repository { nameWithOwner } } } } } } } } }"""

AUTO = "auto"
OWNER = "owner"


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
        worked_sec(t) / t["tool_round_trips"]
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


def load_events(state: Path, projects: Path | None = None, since: float = 0) -> tuple[list[Event], float]:
    """Every signal, and the loss of one round trip. Transcripts are read only when `projects` is given."""
    events: list[Event] = correction_events(state) + caveat_events(state, since)
    if projects is not None:
        events += transcript_events(state, projects, since) + conduct_events(state, projects, since)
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
        worked = worked_sec(row)
        if worked > SLOW_SEC:
            events.append(Event(slow_cause(row), at, worked - SLOW_SEC))
    return events, round_trip_sec(turns)


def turn_times(state: Path) -> list[float]:
    """When each request turn ran: the traffic that before/after counts are compared against."""
    audit = state / "audit.jsonl"
    rows = read_jsonl(audit) if audit.is_file() else ()
    return [at for row in rows if row.get("kind") == "request" and (at := parse_time(row.get("at"))) is not None]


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
    """Why this cause is not filed now, or an empty string. The latest decision decides."""
    last = next(
        (r for r in reversed(list(ledger)) if r.get("cause") == cause and r.get("status") in DECISIONS), None)
    if last is None:
        return ""
    age = now - float(last.get("at") or 0)
    if last.get("status") == "rejected":
        return "rejected"
    if last.get("status") in ("merged", "kept") and age < MEASURE_SEC:
        return "measuring"
    if last.get("status") == "revert_filed":
        return "reverting"
    if last.get("status") == "filed" and age < FILED_HOLD_SEC:
        return "filed"
    return ""


def effect(cause: str, merged_at: float, events: Iterable[Event], now: float) -> dict[str, dict[str, int] | None]:
    """Counts in equal windows before and after a merge; None until the window after it has passed."""
    times = [e.at for e in events if matches(cause, e.cause)]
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
        r.get("status") == "filed" and r.get("trigger") != "threshold"
        and datetime.fromtimestamp(float(r["at"]), KST).date() == today for r in ledger)


def signal_since(ledger: Iterable[Mapping[str, Any]], now: float) -> float:
    """How far back transcripts and messages are read: further when a fix still waits for its seven days."""
    rows = list(ledger)
    measured = {r.get("pr") for r in rows if r.get("status") == "measured" and r.get("window") == "7d"}
    waiting = [
        float(r["at"]) - WEEK for r in rows
        if r.get("status") == "merged" and r.get("pr") and r["pr"] not in measured
    ]
    return min([now - SIGNAL_HORIZON, *waiting])


def not_adopted(ledger: Sequence[Mapping[str, Any]]) -> list[str]:
    """One line per cause whose latest decision is rejected. Codes and numbers only: notes stay local."""
    latest: dict[str, Mapping[str, Any]] = {}
    issues: dict[str, object] = {}
    for row in ledger:
        cause = str(row.get("cause"))
        if row.get("status") in DECISIONS:
            latest.pop(cause, None)
            latest[cause] = row
        if row.get("issue"):
            issues[cause] = row["issue"]
    lines = []
    for cause, row in latest.items():
        if row.get("status") != "rejected":
            continue
        links = [f"#{issues[cause]}"] if cause in issues else []
        links += [f"PR #{row['pr']}"] if row.get("pr") else []
        lines.append(f"- `{cause}`" + (f": {', '.join(links)}" if links else ""))
    return lines[-NOT_ADOPTED_LIMIT:]


def issue_body(top: Candidate, rejected: Sequence[str] = ()) -> str:
    history = [
        "## 채택하지 않은 안",
        "아래 원인의 수정은 앞 회차에서 채택하지 않았다. 연결한 이슈의 판정 근거를 읽고 같은 안을 다시 내지 않는다.",
        *rejected,
        "",
    ] if rejected else []
    return "\n".join([
        "## 목적",
        f"최근 48시간에 시간을 가장 많이 잃은 원인 `{top.cause}` 를 줄인다. 상위 이슈 #1156.",
        "",
        "## 성공 기준 (DoD)",
        "- [ ] 원인을 기록으로 확인하고 결함·오탐·정상 동작 중 하나로 판정해 댓글에 남김",
        "- [ ] 결함이나 오탐이면 재현 시험이 수정 전 실패하고 수정 후 통과하며, 막아야 할 호출은 계속 거부됨",
        f"- [ ] {CLOSING_RULE}",
        "",
        "## 예상 범위",
        "이 원인의 최소 수정. 금지 규칙 추가보다 불필요한 거부와 대기 제거를 먼저 검토한다.",
        "평가 도구, 순위 도구, 보안·결제 가드 변경은 제외",
        "",
        "## 관측",
        f"- 7일 {top.week}건, 24시간 {top.day}건",
        f"- 추정 손실: 48시간 {top.recent_loss:.0f}초, 7일 {top.week_loss:.0f}초",
        "",
        *history,
        "등록: 개선 후보 순위(매일 자동 실행)",
    ])


def promote(state: Path, found: Iterable[Breach], now: float, labels: str, run: Callable[..., str]) -> None:
    """Files every rule over its limit that no open issue or recent fix covers, whatever its rank."""
    for breach in promotable(found, read_ledger(state), now):
        ledger = read_ledger(state)
        number = open_or_create(
            f"개선 후보: {breach.cause}", promotion_body(breach, not_adopted(ledger)), labels, run)
        append_ledger(state, {
            "cause": breach.cause, "status": "filed", "at": now, "issue": int(number), "trigger": "threshold",
            "broken": breach.broken, "subject": breach.subject, "recent_loss": 0,
            "hypothesis": f"`{breach.cause}` 의 24시간 위반 {breach.seen} 이 준다"})
        print(f"promoted #{number} {breach.cause} {breach.seen}")


def gh(*args: str) -> str:
    repo = () if args[0] == "api" else ("-R", REPO)
    return subprocess.run(["gh", *args, *repo], capture_output=True, text=True, timeout=60, check=True).stdout


def open_or_create(title: str, body: str, labels: str, run: Callable[..., str]) -> str:
    found = json.loads(run("issue", "list", "--state", "open", "--limit", "1000", "--json", "number,title"))
    number = next((str(i["number"]) for i in found if i["title"] == title), None)
    if number is None:
        url = run("issue", "create", "--title", title, "--body", body, "--label", labels)
        number = url.strip().rsplit("/", 1)[-1]
    return number


def file_issue(top: Candidate, labels: str, rejected: Sequence[str], run: Callable[..., str]) -> str:
    return open_or_create(f"개선 후보: {top.cause}", issue_body(top, rejected), labels, run)


def outcome(issue: int, run: Callable[..., str]) -> tuple[int, float] | tuple[None, None] | None:
    """How a closed issue ended: its last merged pull request and merge time, or (None, None) without one.

    Returns None while the issue or a pull request for it is still open.
    """
    owner, name = REPO.split("/")
    reply = json.loads(run(
        "api", "graphql", "-f", f"query={_PULLS_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
        "-F", f"number={issue}"))
    found = reply["data"]["repository"]["issue"]
    if found["state"] != "CLOSED":
        return None
    #: A bare mention does not count; the body has to link the issue with a keyword.
    link = re.compile(
        rf"\b(?:refs|close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+(?:#\d+[\s,]+)*#{issue}\b", re.IGNORECASE)
    pulls = [
        source for node in found["timelineItems"]["nodes"]
        if (source := node.get("source")) and source.get("repository", {}).get("nameWithOwner") == REPO
        and link.search(source.get("body") or "")
    ]
    if any(p["state"] == "OPEN" for p in pulls):
        return None
    merged = [(parse_time(p["mergedAt"]), int(p["number"])) for p in pulls if p["state"] == "MERGED"]
    if not merged:
        return None, None
    at, number = max((at, number) for at, number in merged if at is not None)
    return number, at


def pending(ledger: Sequence[Mapping[str, Any]], status: str) -> list[Mapping[str, Any]]:
    """Rows of this status whose issue has not ended yet."""
    return [
        row for index, row in enumerate(ledger)
        if row.get("status") == status
        and not any(later.get("cause") == row.get("cause") and later.get("status") in ("merged", "kept", "rejected")
                    for later in ledger[index + 1:])
    ]


def record_outcomes(state: Path, now: float, run: Callable[..., str]) -> None:
    ledger = read_ledger(state)
    for row in pending(ledger, "filed"):
        ended = outcome(int(row["issue"]), run)
        if ended is None:
            continue
        pr, merged_at = ended
        append_ledger(state, {
            "cause": row["cause"], "status": "rejected" if pr is None else "merged",
            "at": now if merged_at is None else merged_at, "pr": pr, "issue": row["issue"],
            "hypothesis": row.get("hypothesis") or hypothesis(str(row["cause"]), row.get("recent_loss", 0)),
            "note": f"#{row['issue']} 종결" + (": 머지된 PR 없음" if pr is None else "")})
    for row in pending(ledger, "revert_filed"):
        ended = outcome(int(row["issue"]), run)
        if ended is None:
            continue
        if ended[0] is None:
            merged = next(r for r in reversed(ledger) if r.get("pr") == row["pr"] and r.get("status") == "merged")
            append_ledger(state, {
                "cause": row["cause"], "status": "kept", "at": merged["at"], "pr": row["pr"],
                "note": f"#{row['issue']} 종결: 되돌리지 않음"})
        else:
            append_ledger(state, {
                "cause": row["cause"], "status": "rejected", "at": now, "pr": row["pr"],
                "note": f"#{row['issue']} 의 PR #{ended[0]} 로 되돌림"})


def hypothesis(cause: str, recent_loss: object) -> str:
    return f"`{cause}` 를 줄이면 48시간에 {recent_loss}초인 손실이 준다"


def worsened(before: int, after: int, turns_before: int, turns_after: int) -> bool:
    expected = before * turns_after / turns_before if turns_before else float(before)
    return after - expected >= WORSE_MIN_INCREASE and after >= WORSE_RATIO * expected


def revert_body(cause: str, pr: int, window: str, row: Mapping[str, Any]) -> str:
    return "\n".join([
        "## 목적",
        f"PR #{pr} 머지 뒤 원인 `{cause}` 가 늘었다. 그 PR 때문이면 되돌린다. 상위 이슈 #1156.",
        "",
        "## 성공 기준 (DoD)",
        f"- [ ] 증가가 PR #{pr} 때문인지 기록으로 확인해 댓글에 남김",
        f"- [ ] PR #{pr} 때문이면 되돌리는 PR 을 머지",
        "- [ ] 아니면 PR 을 만들지 않고 근거를 댓글에 남긴 뒤 종결",
        "",
        "## 관측",
        f"- 머지 전후 {window} 건수: {row['before']}건에서 {row['after']}건",
        f"- 같은 구간 전체 턴: {row['turns_before']}건에서 {row['turns_after']}건",
        "",
        "등록: 개선 후보 효과 비교(자동 실행)",
    ])


def record_effects(state: Path, events: Sequence[Event], turns: Sequence[float], now: float, labels: str,
                   run: Callable[..., str]) -> None:
    """Writes each finished before/after window of a merged fix once, filing a revert issue if it got worse."""
    ledger = read_ledger(state)
    done = {(r.get("pr"), r.get("window")) for r in ledger if r.get("status") == "measured"}
    reverting = {r.get("pr") for r in ledger if r.get("status") == "revert_filed"}
    for index, fix in enumerate(ledger):
        cause, pr = str(fix.get("cause")), fix.get("pr")
        if fix.get("status") != "merged" or not pr:
            continue
        if any(r.get("cause") == cause and r.get("status") == "rejected" for r in ledger[index + 1:]):
            continue
        merged_at = float(fix["at"])
        for window, counts in effect(cause, merged_at, events, now).items():
            if counts is None or (pr, window) in done:
                continue
            span = DAY if window == "24h" else WEEK
            row = {
                "cause": cause, "status": "measured", "at": now, "pr": pr, "window": window, **counts,
                "turns_before": sum(merged_at - span < t <= merged_at for t in turns),
                "turns_after": sum(merged_at < t <= merged_at + span for t in turns),
            }
            row["worsened"] = worsened(
                counts["before"], counts["after"], row["turns_before"], row["turns_after"])
            if row["worsened"] and pr not in reverting:
                number = open_or_create(
                    f"개선 되돌리기: {cause} PR #{pr}", revert_body(cause, int(pr), window, row), labels, run)
                append_ledger(state, {
                    "cause": cause, "status": "revert_filed", "at": now, "pr": pr, "issue": int(number)})
                reverting.add(pr)
                print(f"filed revert #{number} {cause}")
            append_ledger(state, row)
            done.add((pr, window))


def follow_up(state: Path, events: Sequence[Event], turns: Sequence[float], now: float, labels: str,
              run: Callable[..., str] = gh) -> None:
    record_outcomes(state, now, run)
    record_effects(state, events, turns, now, labels, run)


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
    parser.add_argument("--projects-dir", type=Path, default=Path.home() / ".claude" / "projects",
                        help="Claude Code session transcripts")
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
    since = signal_since(read_ledger(args.state_dir), now)
    if args.file_issue:
        label_corrections(args.state_dir, since)
    events, trip = load_events(args.state_dir, args.projects_dir, since)
    if args.file_issue:
        follow_up(args.state_dir, events, turn_times(args.state_dir), now, args.labels, gh)
    ledger = read_ledger(args.state_dir)
    ranked = rank(events, trip, now)
    print(render(ranked, ledger, events, trip, now, args.top))
    over = breaches(args.state_dir, args.projects_dir, ledger, now)
    for breach in over:
        print(f"over limit: {breach.cause} {breach.seen}")
    if args.file_issue:
        promote(args.state_dir, over, now, args.labels, gh)
        ledger = read_ledger(args.state_dir)
    if args.file_issue and not filed_today(ledger, now):
        top = pick(ranked, ledger, now)
        if top is None:
            print("nothing to file")
            return 0
        number = file_issue(top, args.labels, not_adopted(ledger), gh)
        append_ledger(args.state_dir, {
            "cause": top.cause, "status": "filed", "at": now, "issue": int(number),
            "week": top.week, "day": top.day, "recent_loss": round(top.recent_loss),
            "hypothesis": hypothesis(top.cause, round(top.recent_loss))})
        print(f"filed #{number} {top.cause}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
