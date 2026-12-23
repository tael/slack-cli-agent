#!/usr/bin/env python3
"""Turn give-up records of the Stop hook's verify log into bd tickets, one per cause.

    tools/give_up_tickets.py --log FILE [--log FILE ...] [--apply] [--daily-cap N] [--repo DIR] [--state FILE]

The give_up class failed validation against labels. Keep to the dry run: do not pass --apply and do not
schedule this tool until the classifier is fixed and validated.

Without --apply it only prints the plan. A record is the last evidence line of one turn; only the
give_up class counts. The cause comes from the first match of:

- permission: a guard denial, or a permission word in what the log-mode rules matched
- tool: a tool error, or a tool-failure word there
- skill: the word skill there
- guidance: everything else

An open ticket of the same cause (by label) gets a comment, otherwise a ticket is created, at most
--daily-cap a day; records over the cap wait for a later run. Each handled record leaves a marker in
the ticket text and in the state file, so a rerun repeats nothing even when the state file is lost.
The ticket carries ids and counts only, never answer wording.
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
from agent_bus_bd_bridge import Runner, subprocess_runner
from guard_fire_tally import read_jsonl

from slack_cli_agent.core.timezones import KST
from slack_cli_agent.storage.atomic_file import write_text_atomic

LABEL = "self-improve"
OPEN_STATUSES = "open,in_progress,blocked,deferred"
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

    @property
    def marker(self) -> str:
        return f"rec:{self.key}"


def classify(row: Mapping[str, Any], matched: str) -> str:
    """``<category>-<rule>`` of one evidence line; ``matched`` is what the log-mode rules quoted."""
    rule = "gave_up" if "gave_up" in row.get("candidates", ()) else "left_pending"
    counted = {"permission": row.get("guard_denials"), "tool": row.get("errors")}
    for category, words in _WORDS:
        if counted.get(category) or words.search(matched):
            return f"{category}-{rule}"
    return f"guidance-{rule}"


def _record(row: Mapping[str, Any], matched: str) -> Record:
    session, turn = str(row.get("session") or ""), str(row.get("turn") or "")
    key = hashlib.sha256(f"{session}\n{turn}".encode()).hexdigest()[:12]
    counts = " ".join(f"{name}={row.get(name, 0)}" for name in _COUNTS)
    line = f"rec:{key} {row.get('t', '')} session={session} turn={turn} {counts}"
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


def open_ticket(bd: Runner, cause: str) -> tuple[str, str]:
    """(id, all its text) of the open ticket for a cause, or two empty strings."""
    labels = f"{LABEL},cause-{cause}"
    issues = json.loads(bd(["list", "--label", labels, "--status", OPEN_STATUSES, "--limit", "0", "--json"]) or "[]")
    if not issues:
        return "", ""
    first = min(issues, key=lambda issue: str(issue["id"]))
    comments = json.loads(bd(["comments", str(first["id"]), "--json"]) or "[]")
    texts = [str(first.get("description") or ""), *(str(c.get("text") or "") for c in comments)]
    return str(first["id"]), "\n".join(texts)


def body(cause: str, records: Sequence[Record]) -> str:
    head = f"실제 포기(give_up) {len(records)}건, 원인 {cause}. 분류기는 라벨 검증 전이다."
    return "\n".join([head, *(r.line for r in records)])


def _create(bd: Runner, cause: str, text: str) -> str:
    title = f"자가 개선: 실제 포기 원인 {cause}"
    return bd(["create", title, "-d", text, "-l", f"{LABEL},cause-{cause}", "-p", "2", "--silent"]).strip()


class Filing:
    """One run over the pending records of each cause."""

    def __init__(self, bd: Runner, state: dict[str, dict[str, Any]], *, apply: bool, cap: int, day: str) -> None:
        self._bd = bd
        self.state = state
        self._apply = apply
        self._cap = cap
        self._day = day

    def file(self, cause: str, records: Sequence[Record]) -> str:
        ticket, text = open_ticket(self._bd, cause)
        fresh = [r for r in records if r.marker not in text]
        self.state["done"].update({r.key: ticket for r in records if r.marker in text})
        if not fresh:
            return f"[기록됨] {cause} {ticket} {len(records)}건"
        if not ticket and self.state["created"].get(self._day, 0) >= self._cap:
            return f"[보류] {cause} {len(fresh)}건: 하루 티켓 상한 {self._cap}"
        kind = "comment" if ticket else "create"
        if not self._apply:
            self._count_created(ticket)
            return f"[예행] {kind} {cause} {ticket or '새 티켓'} {len(fresh)}건"
        if ticket:
            self._bd(["comments", "add", ticket, body(cause, fresh)])
        else:
            ticket = _create(self._bd, cause, body(cause, fresh))
            self._count_created("")
        self.state["done"].update({r.key: ticket for r in fresh})
        return f"[완료] {kind} {cause} {ticket} {len(fresh)}건"

    def _count_created(self, ticket: str) -> None:
        if not ticket:
            self.state["created"][self._day] = self.state["created"].get(self._day, 0) + 1


def _summary(records: Sequence[Record]) -> str:
    counts = Counter(r.end_class for r in records)
    shown = ", ".join(f"{name} {counts[name]}" for name in CLASSES)
    return f"판정 기록 {len(records)}턴: {shown}"


def run(
    logs: Sequence[Path], bd: Runner, state_path: Path, *, apply: bool, cap: int, now: datetime,
) -> list[str]:
    records = read_records(logs)
    state = load_state(state_path)
    pending: dict[str, list[Record]] = {}
    for record in records:
        if record.end_class == "give_up" and record.key not in state["done"]:
            pending.setdefault(record.cause, []).append(record)
    filing = Filing(bd, state, apply=apply, cap=cap, day=now.astimezone(KST).strftime("%Y-%m-%d"))
    report = [_summary(records)]
    for cause, group in sorted(pending.items()):
        try:
            report.append(filing.file(cause, group))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            report.append(f"[실패] {cause} {len(group)}건: {exc}")
        if apply:
            write_text_atomic(state_path, json.dumps(filing.state, ensure_ascii=False))
    return report


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--log", type=Path, action="append", required=True, help="finish-hook-verify.jsonl 경로")
    ap.add_argument("--apply", action="store_true", help="bd 에 쓴다. 분류기 검증 실패라 사용 금지. 기본은 예행")
    ap.add_argument("--daily-cap", type=int, default=DEFAULT_CAP, help="하루에 새로 만드는 티켓 수 상한")
    ap.add_argument("--repo", type=Path, default=Path.cwd(), help="bd 저장소")
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE)
    args = ap.parse_args(argv)
    missing = [str(p) for p in args.log if not p.is_file()]
    if missing:
        print(f"로그 파일 없음: {', '.join(missing)}", file=sys.stderr)
        return 1

    def bd(cmd: list[str]) -> str:
        return subprocess_runner(["bd", *cmd], cwd=args.repo)

    lines = run(args.log, bd, args.state, apply=args.apply, cap=args.daily_cap, now=datetime.now(KST))
    print("\n".join(lines))
    return 1 if any(ln.startswith("[실패]") for ln in lines) else 0


if __name__ == "__main__":
    sys.exit(main())
