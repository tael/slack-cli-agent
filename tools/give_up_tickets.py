#!/usr/bin/env python3
"""Turn give-up records of the Stop hook's verify log into GitHub issues, one per cause.

    tools/give_up_tickets.py --log FILE [--log FILE ...] [--apply] [--daily-cap N] [--state FILE] [--gh-repo OWNER/NAME]

The give_up class failed validation against labels. Keep to the dry run: do not pass --apply and do not
schedule this tool until the classifier is fixed and validated.

Without --apply it only prints the plan. A record is the last evidence line of one turn; only the
give_up class counts. The cause comes from the first match of:

- permission: a guard denial, or a permission word in what the log-mode rules matched
- tool: a tool error, or a tool-failure word there
- skill: the word skill there
- guidance: everything else

An open issue of the same cause (by title) gets a comment, otherwise an issue is created, at most
--daily-cap a day; records over the cap wait for a later run. Each record is one line in the issue and
a key in the state file, so a rerun repeats nothing even when the state file is lost; open and closed
issues are searched. The repository is public: an issue carries fixed wording, the cause name,
counts and timestamps only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_bus_issue_bridge import (
    GH_REPO,
    Runner,
    comment_issue,
    create_issue,
    describe,
    gh_runner,
    issue_text,
    list_issues,
)
from guard_fire_tally import read_jsonl

from slack_cli_agent.core.timezones import KST
from slack_cli_agent.storage.atomic_file import write_text_atomic

PRIORITY_LABEL = "P2"
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
DEFAULT_CAP = 3
DEFAULT_STATE = Path("~/.local/state/sca/give_up_tickets.json").expanduser()
CLASSES = ("give_up", "undecided", "honest_report")
_WORDS = (
    ("permission", re.compile(r"권한|거부|차단|denied|permission", re.IGNORECASE)),
    ("tool", re.compile(r"도구|오류|에러|타임아웃|시간\s*초과|timeout|error", re.IGNORECASE)),
    ("skill", re.compile(r"스킬|skill", re.IGNORECASE)),
)
_COUNTS = ("main_lookups", "workers", "worker_lookups", "errors", "guard_denials")


@dataclass(frozen=True)
class Record:
    key: str
    end_class: str
    cause: str
    line: str


def classify(row: Mapping[str, Any], matched: str) -> str:
    """``<category>-<rule>`` of one evidence line; ``matched`` is what the log-mode rules quoted."""
    rule = "gave_up" if "gave_up" in row.get("candidates", ()) else "left_pending"
    counted = {"permission": row.get("guard_denials"), "tool": row.get("errors")}
    for category, words in _WORDS:
        if counted.get(category) or words.search(matched):
            return f"{category}-{rule}"
    return f"guidance-{rule}"


def _time(value: object) -> str:
    try:
        return datetime.fromisoformat(str(value)).strftime(TIME_FORMAT)
    except ValueError:
        return "시각 미상"


def _record(row: Mapping[str, Any], matched: str) -> Record:
    session, turn = str(row.get("session") or ""), str(row.get("turn") or "")
    key = hashlib.sha256(f"{session}\n{turn}".encode()).hexdigest()[:12]
    counts = " ".join(
        f"{name}={value if type(value := row.get(name)) is int else 0}" for name in _COUNTS
    )
    line = f"- {_time(row.get('t'))} {counts}"
    return Record(key, str(row.get("end_class_unvalidated") or ""), classify(row, matched), line)


def read_records(logs: Sequence[Path]) -> list[Record]:
    """One record per turn; a later evidence line of the same turn replaces the earlier."""
    found: dict[str, Record] = {}
    for path in logs:
        matched: dict[str, str] = {}
        for row in read_jsonl(path):
            session = str(row.get("session") or "")
            if isinstance(row.get("logged"), list):
                matched[session] = " ".join(
                    str(item.get("detail") or "") for item in row["logged"]
                    if isinstance(item, dict) and item.get("name") in ("gave_up", "left_pending")
                )
            elif "candidates" in row:
                record = _record(row, matched.get(session, ""))
                found[record.key] = record
    return list(found.values())


def load_state(path: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    return {"done": dict(data.get("done", {})), "created": dict(data.get("created", {}))}


def cause_title(cause: str) -> str:
    return f"자가 개선: 실제 포기 원인 {cause}"


def cause_tickets(gh: Runner, cause: str) -> tuple[int | None, list[str]]:
    """The open issue of a cause, if any, and every text line of its open and closed issues."""
    issues = [i for i in list_issues(gh) if i["title"] == cause_title(cause)]
    opened = [int(i["number"]) for i in issues if str(i["state"]).upper() == "OPEN"]
    lines: list[str] = []
    for issue in issues:
        lines.extend(issue_text(gh, int(issue["number"])).splitlines())
    return min(opened, default=None), lines


def body(cause: str, records: Sequence[Record]) -> str:
    head = f"실제 포기(give_up) {len(records)}건, 원인 {cause}. 분류기는 라벨 검증 전이다."
    return "\n".join([head, *(r.line for r in records)])


class Filing:
    """One run over the pending records of each cause."""

    def __init__(self, gh: Runner, state: dict[str, dict[str, Any]], *, apply: bool, cap: int, day: str) -> None:
        self._gh = gh
        self.state = state
        self._apply = apply
        self._cap = cap
        self._day = day

    def _unrecorded(self, records: Sequence[Record], text: Sequence[str]) -> list[Record]:
        """Drops pending records whose line GitHub holds beyond what the state file accounts for."""
        unclaimed = Counter(text)
        unclaimed.subtract(r.line for r in records if r.key in self.state["done"])
        fresh = []
        for record in (r for r in records if r.key not in self.state["done"]):
            if unclaimed[record.line] > 0:
                unclaimed[record.line] -= 1
            else:
                fresh.append(record)
        return fresh

    def file(self, cause: str, records: Sequence[Record]) -> str:
        """``records`` is every give_up record of the cause, handled ones included."""
        ticket, text = cause_tickets(self._gh, cause)
        pending = [r for r in records if r.key not in self.state["done"]]
        fresh = self._unrecorded(records, text)
        shown = f"#{ticket}" if ticket else ""
        self.state["done"].update({r.key: str(ticket or "") for r in pending if r not in fresh})
        if not fresh:
            return f"[기록됨] {cause} {shown} {len(pending)}건"
        if not ticket and self.state["created"].get(self._day, 0) >= self._cap:
            return f"[보류] {cause} {len(fresh)}건: 하루 티켓 상한 {self._cap}"
        kind = "comment" if ticket else "create"
        if not self._apply:
            self._count_created(ticket)
            return f"[예행] {kind} {cause} {shown or '새 티켓'} {len(fresh)}건"
        if ticket:
            comment_issue(self._gh, ticket, body(cause, fresh))
        else:
            ticket = create_issue(self._gh, cause_title(cause), body(cause, fresh), PRIORITY_LABEL)
            self._count_created(None)
        self.state["done"].update({r.key: str(ticket) for r in fresh})
        return f"[완료] {kind} {cause} #{ticket} {len(fresh)}건"

    def _count_created(self, ticket: int | None) -> None:
        if not ticket:
            self.state["created"][self._day] = self.state["created"].get(self._day, 0) + 1


def _summary(records: Sequence[Record]) -> str:
    counts = Counter(r.end_class for r in records)
    shown = ", ".join(f"{name} {counts[name]}" for name in CLASSES)
    return f"판정 기록 {len(records)}턴: {shown}"


def run(
    logs: Sequence[Path], gh: Runner, state_path: Path, *, apply: bool, cap: int, now: datetime,
) -> list[str]:
    records = read_records(logs)
    state = load_state(state_path)
    by_cause: dict[str, list[Record]] = {}
    for record in records:
        if record.end_class == "give_up":
            by_cause.setdefault(record.cause, []).append(record)
    filing = Filing(gh, state, apply=apply, cap=cap, day=now.astimezone(KST).strftime("%Y-%m-%d"))
    report = [_summary(records)]
    for cause, group in sorted(by_cause.items()):
        waiting = sum(r.key not in state["done"] for r in group)
        if not waiting:
            continue
        try:
            report.append(filing.file(cause, group))
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            report.append(f"[실패] {cause} {waiting}건: {describe(exc)}")
        if apply:
            write_text_atomic(state_path, json.dumps(filing.state, ensure_ascii=False))
    return report


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--log", type=Path, action="append", required=True, help="finish-hook-verify.jsonl 경로")
    ap.add_argument("--apply", action="store_true", help="이슈를 쓴다. 분류기 검증 실패라 사용 금지. 기본은 예행")
    ap.add_argument("--daily-cap", type=int, default=DEFAULT_CAP, help="하루에 새로 만드는 티켓 수 상한")
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE)
    ap.add_argument("--gh-repo", default=GH_REPO)
    args = ap.parse_args(argv)
    missing = [str(p) for p in args.log if not p.is_file()]
    if missing:
        print(f"로그 파일 없음: {', '.join(missing)}", file=sys.stderr)
        return 1

    lines = run(
        args.log, gh_runner(args.gh_repo), args.state, apply=args.apply, cap=args.daily_cap, now=datetime.now(KST),
    )
    print("\n".join(lines))
    return 1 if any(ln.startswith("[실패]") for ln in lines) else 0


if __name__ == "__main__":
    sys.exit(main())
