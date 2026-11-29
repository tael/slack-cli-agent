"""One-off tool: backfill a thread ledger from the bot's markdown response archive."""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

KST = timezone(timedelta(hours=9))

# Only this exact header starts a section; answers contain their own "## " titles.
SECTION_RE = re.compile(r"^## (\d{2}):(\d{2}) KST · (\S+)[ \t]*$", re.MULTILINE)
DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")
FOOTER_RE = re.compile(r"\n+> 걸린 시간 :.*\Z", re.DOTALL)


class Turn(NamedTuple):
    ts: str
    asker: str
    question: str
    answer: str


def _field(body: str, label: str) -> str:
    match = re.search(rf"^- {label} : (.*)$", body, re.MULTILINE)
    return match.group(1).strip() if match else ""


def parse_archive_file(path: Path, thread_ts: str) -> list[Turn]:
    """Return successful turns of one thread from one dated archive file."""
    match = DATE_FILE_RE.match(path.name)
    if not match:
        return []
    day = datetime.strptime(match.group(1), "%Y-%m-%d").replace(tzinfo=KST)
    text = path.read_text(encoding="utf-8")
    headers = list(SECTION_RE.finditer(text))
    turns: list[Turn] = []
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        if header.group(3) != "성공":
            continue
        body = text[header.end() : end]
        if _field(body, "스레드") != thread_ts:
            continue
        q_at = body.find("### 질문")
        a_at = body.find("### 응답")
        if q_at < 0 or a_at < q_at:
            continue
        question = body[q_at + len("### 질문") : a_at].strip()
        answer = FOOTER_RE.sub("", body[a_at + len("### 응답") :].rstrip()).strip()
        moment = day.replace(hour=int(header.group(1)), minute=int(header.group(2)))
        turns.append(Turn(str(int(moment.timestamp())), _field(body, "질문자"), question, answer))
    return turns


def collect_turns(archive_dir: Path, thread_ts: str) -> list[Turn]:
    """Collect turns in date then time order with unique epoch-second timestamps."""
    turns: list[Turn] = []
    for path in sorted(archive_dir.glob("*.md")):
        turns.extend(parse_archive_file(path, thread_ts))
    turns.sort(key=lambda turn: int(turn.ts))
    used: set[int] = set()
    unique: list[Turn] = []
    for turn in turns:
        value = int(turn.ts)
        while value in used:
            value += 1
        used.add(value)
        unique.append(turn._replace(ts=str(value)))
    return unique


def _brief(turn: Turn) -> str:
    stamp = datetime.fromtimestamp(int(turn.ts), KST).strftime("%Y-%m-%d %H:%M:%S")
    question = " ".join(turn.question.split())[:60]
    answer = " ".join(turn.answer.split())[:60]
    return f"{stamp} | {turn.asker} | Q: {question} | A: {answer}"


def run(
    archive_dir: Path,
    channel: str,
    thread_ts: str,
    ledger_root: Path | None,
    *,
    dry_run: bool,
    ledger_factory: Callable[[Path], object] | None = None,
    out: Callable[[str], None] = print,
) -> int:
    turns = collect_turns(archive_dir, thread_ts)
    if dry_run:
        out(f"추출한 턴 수 : {len(turns)}")
        for turn in turns[:3]:
            out(f"처음 | {_brief(turn)}")
        for turn in turns[-3:]:
            out(f"끝 | {_brief(turn)}")
        return len(turns)
    if ledger_root is None:
        raise ValueError("--ledger-root 가 필요함")
    if ledger_factory is None:
        # Deferred so --dry-run works without the ledger module.
        from slack_cli_agent.core.thread_ledger import ThreadLedger

        ledger_factory = ThreadLedger
    ledger = ledger_factory(ledger_root)
    for turn in turns:
        ledger.append(  # type: ignore[attr-defined]
            channel,
            thread_ts,
            ts=turn.ts,
            asker=turn.asker,
            question=turn.question,
            answer=turn.answer,
        )
    out(f"장부에 채운 턴 수 : {len(turns)}")
    return len(turns)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-dir", type=Path, required=True)
    parser.add_argument("--channel", required=True)
    parser.add_argument("--thread-ts", required=True)
    parser.add_argument("--ledger-root", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    run(
        args.archive_dir,
        args.channel,
        args.thread_ts,
        args.ledger_root,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
