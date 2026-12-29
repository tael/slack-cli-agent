"""Finds cautions in posted answers that nothing in the conversation called for.

    tools/answer_caveats.py --state-dir DIR            # record new findings, print the last 24 hours
    tools/answer_caveats.py --state-dir DIR --digest   # the same, but prints only once per KST day

Runs after the answer is posted and never delays or blocks it. Findings go to
<state dir>/answer-caveats.jsonl with the sentence; only codes and counts are printed.
improvement_signals.py feeds the same findings to the improvement ranking.
The printed text ends with the counts of turn_conduct.py.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import turn_conduct
from guard_fire_tally import parse_time, read_jsonl

from slack_cli_agent.core.timezones import KST
from slack_cli_agent.guard.hookkit import append_jsonl

LOG = "answer-caveats.jsonl"
DAY = 86400

#: "inquiry" is advice where it ends the sentence or an asking verb follows; elsewhere it names a thing.
_ASK = r"문의(?=\W*$|(?:를|는|가)? ?(?:하|해(?!결|석|당)|바|드리|드려|권|추천|필요|요망|좋|안전|후(?!속)|뒤))"
_HEDGE = (
    r"(?:수 있(?:으니|음|어|습니다)|확인(?:이|도)? ?필요|확인해|"
    r"검토(?:가|도)? ?필요|" + _ASK + r"|주의)"
)


@dataclass(frozen=True)
class Rule:
    code: str
    #: What the sentence has to say.
    said: re.Pattern[str]
    #: Words of the person that make the subject theirs, so the answer may discuss it.
    raised: re.Pattern[str]


RULES = (
    Rule(
        "ownership",
        re.compile(
            r"(?:개인|본인|회사) ?소유(?:인지|가 맞는지| ?여부)"
            r"|회사(?:에서|가)? ?지급(?:한|된|품)[^.]{0,20}(?:이?면|인지)"),
        re.compile(r"소유|지급|회사 ?(?:노트북|기기|장비|컴퓨터)"),
    ),
    Rule(
        "policy",
        re.compile(r"(?:보안|회사|사내) ?(?:정책|규정)[^.]{0,40}" + _HEDGE),
        re.compile(r"보안|정책|규정"),
    ),
    Rule(
        "redaction",
        re.compile(
            r"(?:가리고|가린 (?:뒤|후|다음)|가려서|지우고|마스킹(?:해서|하고| 후))"
            r" ?(?:올리|올려|보내|공유|첨부|촬영|찍|캡처)"),
        re.compile(r"가리|가려|마스킹|개인정보|일련번호|제품 ?키|비밀번호"),
    ),
    Rule(
        "legal",
        re.compile(r"(?:약관|법률|법적|불법)[^.]{0,40}" + _HEDGE),
        re.compile(r"약관|법률|법적|불법|합법|소송|계약|규제"),
    ),
    Rule(
        "consent",
        re.compile(r"^\W*동의(?:\*\*)? ?:|동의(?:를|부터)? ?(?:먼저 )?(?:받아야|받았는지|구해야)"),
        re.compile(r"동의|허락"),
    ),
)
#: The answer names what the caution rests on, or repeats someone's words instead of giving advice.
_GROUNDED = re.compile(
    r"https?://|제? ?\d+(?:\.\d+)? ?(?:조|항)|(?:약관|정책|규정) ?\d|확인(?:됨|함|했)|[\"“「`]|^\s*(?:>|&gt;)")
_SENTENCE = re.compile(r"\n|(?<=[.!?])\s+")


@dataclass(frozen=True)
class Finding:
    key: str
    at: float
    code: str
    sentence: str


def caveats(answer: str, asked: str) -> list[tuple[str, str]]:
    """(code, sentence) for each unfounded caution in `answer`; `asked` is what the person wrote so far."""
    rules = [rule for rule in RULES if not rule.raised.search(asked)]
    return [
        (rule.code, sentence.strip())
        for sentence in _SENTENCE.split(answer) if not _GROUNDED.search(sentence)
        for rule in rules if rule.said.search(sentence)
    ]


def findings(rows: Iterable[Mapping[str, Any]], since: float = 0) -> Iterator[Finding]:
    """Findings in the posted answers among audit rows, oldest first."""
    asked: dict[tuple[str, str], str] = {}
    for row in rows:
        if row.get("kind") != "request":
            continue
        thread = (str(row.get("channel")), str(row.get("thread_ts")))
        asked[thread] = f"{asked.get(thread, '')}\n{row.get('question') or ''}"
        at = parse_time(row.get("at"))
        if at is None or at <= since or not row.get("posted"):
            continue
        for code, sentence in caveats(str(row.get("answer") or ""), asked[thread]):
            yield Finding(f"{thread[0]}/{row.get('message_ts')}", at, code, sentence)


def posted_findings(state: Path, since: float = 0) -> list[Finding]:
    audit = state / "audit.jsonl"
    return list(findings(read_jsonl(audit), since)) if audit.is_file() else []


def record(state: Path, found: Iterable[Finding]) -> int:
    """Appends the findings the log does not hold yet."""
    path = state / LOG
    known = {(r.get("key"), r.get("code"), r.get("sentence")) for r in (read_jsonl(path) if path.is_file() else ())}
    new = [f for f in found if (f.key, f.code, f.sentence) not in known]
    for f in new:
        append_jsonl(path, {"key": f.key, "at": f.at, "code": f.code, "sentence": f.sentence})
    return len(new)


def summary(found: Sequence[Finding], now: float) -> str:
    day = Counter(f.code for f in found if f.at > now - DAY)
    week = sum(f.at > now - 7 * DAY for f in found)
    parts = ", ".join(f"{code} {count}" for code, count in day.most_common()) or "없음"
    return f"근거 없는 주의 문구 (게시된 답 사후 탐지) : 24시간 {sum(day.values())}건({parts}), 7일 {week}건"


def digest_due(state: Path, now: float) -> bool:
    """True once per KST day, from nine in the morning."""
    at = datetime.fromtimestamp(now, KST)
    marker = state / "answer-caveats-digest"
    today = at.date().isoformat()
    if at.hour < 9 or (marker.is_file() and marker.read_text(encoding="utf-8").strip() == today):
        return False
    marker.write_text(today, encoding="utf-8")
    return True


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--projects-dir", type=Path, default=turn_conduct.PROJECTS)
    parser.add_argument("--digest", action="store_true")
    args = parser.parse_args(argv)
    now = time.time()
    found = posted_findings(args.state_dir, now - 7 * DAY)
    record(args.state_dir, found)
    if not args.digest or digest_due(args.state_dir, now):
        print(summary(found, now))
        print(turn_conduct.summary(turn_conduct.turns(args.state_dir, args.projects_dir, now - 7 * DAY), now))
    return 0


if __name__ == "__main__":
    sys.exit(main())
