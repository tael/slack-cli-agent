"""Finds turns that broke a working rule, from the audit log and the session transcripts.

    tools/turn_conduct.py --state-dir DIR [--days 30] [--by channel|week|requester]

    missing_eta_on_start  a turn of LONG_SEC or more that showed no finish time in its first START_SEC,
                          neither in a text nor on the posted progress card
    eta_missed            the card's finish time at START_SEC was less than half of what a long turn took
    stale_start           repository work begun without looking at the remote state first
    activity_report       a long turn whose answer puts the list of things done first
    unverified_handover   an answer that sends the reader to a browser tab left open, with no check that it is open
    handed_over           a posted answer that leaves a lookup to the reader and names no other source tried

Only measures: nothing here delays or blocks a turn. The output holds counts, never message text.
A turn whose transcript is gone is left out of the rules that need it and counted as unmeasured.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from aside_tab import SHOWN
from guard_fire_tally import parse_time, read_jsonl

from slack_cli_agent.core.timezones import KST

DAY = 86400
PROJECTS = Path.home() / ".claude" / "projects"
LONG_SEC = 180
START_SEC = 120
#: A remote lookup this recent in the same session still counts as the current state.
FRESH_SEC = 1800

#: A finish time needs a number: a promise to share one later does not count.
_ETA = re.compile(
    r"ETA[^\d]{0,60}\d{1,2}:\d{2}|ETA[^\n]{0,10}\d+ ?(?:분|시간)"
    r"|남은 시간[^\n]{0,10}\d"
    r"|\d{1,2}:\d{2} ?(?:쯤|경|까지|완료|종료|예정|회신)"
    r"|\d[^\n]{0,12}(?:완료|종료) ?예정"
    r"|\d+ ?(?:분|시간) ?(?:안에|이내|내로|내외|정도|뒤|후|소요|걸)"
)
_FRESH = re.compile(
    r"\bgit (?:-C \S+ )?(?:fetch|pull|ls-remote|clone)\b|\bgh (?:pr|issue|run|api|repo|search)\b|\bcurl\b[^\n]*https?://")
_REPO_START = re.compile(r"\bgit (?:-C \S+ )?(?:worktree add|switch -c|checkout -b|commit)\b")
_OUTSIDE_MODEL = re.compile(r"\b(?:codex|agy-run)\b[^\n]*(?:github\.com|저장소|\bPR\b|코드 ?리뷰)")

_HANDED_OVER = re.compile(
    r"(?:직접|브라우저(?:로|에서))[^\n]{0,24}(?:확인|접속|검색|조회|열어)[^.\n]{0,10}"
    r"(?:필요|바람|권장|해 ?주|해야|하면 됨|하세요|할 것)")
#: Without a failed lookup the sentence is an instruction the reader asked for.
_FAILED = re.compile(r"차단|막[혀힘]|거부|(?:확인|조회|접속)(?:은|이)? ?(?:못|불가|실패)|(?:읽|열)지 못|\b40[34]\b")
_TRIED = re.compile(
    r"\b40[34]\b[^\n]*,[^\n]*(?:\b40[34]\b|없음)"
    r"|시도|다른 (?:경로|출처|검색어)|(?:검색|공고 원문|캐시)(?:으로|로|에서)?도")
#: Quoted words are someone else's, and a line about a tab the reader opened asks for a reload.
_QUOTED = re.compile(r"[\"“「][^\"”」\n]*[\"”」]|`[^`\n]*`|^\s*(?:>|&gt;).*", re.MULTILINE)
_LEFT_OPEN = re.compile(r"(?:열어|띄워) ?(?:둔|뒀|두었|놓은|놨|놓았)|열려 ?있(?:고|음|으니|어|습니다)")
_BROWSER = re.compile(r"탭|창|화면|브라우저|어사이드|플레이라이트|크롬|Aside", re.IGNORECASE)
_ASKED_ACT = re.compile(r"로그인|입력|누르|눌러|클릭|승인|인증|결제|등록|선택")
_ASIDE = re.compile(r"어사이드|\bAside\b", re.IGNORECASE)
_SHOWN = re.compile(rf"^{SHOWN} \{{", re.MULTILINE)
#: The bot's own browser keeps its tabs, so reading the page or sharing it by link is the check there.
_BOT_BROWSER = re.compile(r"(?:\$B|browser\.mjs\"?) (?:handover|snapshot|screenshot|status)\b")
_ACTIVITY_HEADING = re.compile(r"^\W*(?:처리한|수행한|진행한|한) (?:일|작업|내용)")
_HEADING = re.compile(r"^(?:#{1,4} |\*\*[^*\n]+\*\*\s*$).*", re.MULTILINE)
_NOTICE = re.compile(r"^\s*\[FROM: sca-bridge\]")


@dataclass(frozen=True)
class Turn:
    at: float
    channel: str
    requester: str
    long: bool
    measured: bool
    broken: frozenset[str]
    #: The rules this turn could have broken: the denominator.
    subject: frozenset[str]


@dataclass(frozen=True)
class Step:
    at: float
    kind: str
    text: str
    worker: str = ""
    #: Which browser check the result holds: "aside", "bot" or none.
    checked: str = ""


def steps(path: Path) -> list[Step]:
    """The main agent's texts and tool calls of one transcript, in order."""
    found: list[Step] = []
    calls: dict[str, int] = {}
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            #: Results are long, so only the ones a browser check can be in are parsed.
            if '"tool_result"' in line and (SHOWN in line or any(call in line for call in calls)):
                note_check(line, found, calls)
            if '"assistant"' not in line:
                continue
            try:
                row = json.loads(line)
                at, content = parse_time(row.get("timestamp")), row["message"]["content"]
            except (ValueError, KeyError, TypeError):
                continue
            if row.get("type") != "assistant" or row.get("isSidechain") or at is None or not isinstance(content, list):
                continue
            for block in content:
                if block.get("type") == "text":
                    found.append(Step(at, "text", str(block.get("text") or "")))
                elif block.get("type") == "tool_use":
                    given = block.get("input") or {}
                    text = str(given.get("command") or given.get("prompt") or "")
                    worker = str(given.get("subagent_type") or "")
                    if _BOT_BROWSER.search(text) or "aside_tab" in text or worker:
                        calls[str(block.get("id"))] = len(found)
                    found.append(Step(at, str(block.get("name")), text, worker))
    return found


def note_check(line: str, found: list[Step], calls: Mapping[str, int]) -> None:
    """Marks the calls whose results in this transcript line show a page open."""
    try:
        content = json.loads(line)["message"]["content"]
    except (ValueError, KeyError, TypeError):
        return
    for block in content if isinstance(content, list) else ():
        at = calls.get(str(block.get("tool_use_id")))
        if at is None or block.get("is_error"):
            continue
        given = block.get("content")
        text = given if isinstance(given, str) else "\n".join(str(part.get("text") or "") for part in given or ())
        if _SHOWN.search(text):
            found[at] = replace(found[at], checked="aside")
        elif _BOT_BROWSER.search(found[at].text):
            found[at] = replace(found[at], checked="bot")


def left_open(answer: str) -> str:
    """The first sentence that sends the reader to a tab the bot left open."""
    for sentence in re.split(r"\n|(?<=[.!?])\s+", _QUOTED.sub("", answer)):
        if all(p.search(sentence) for p in (_LEFT_OPEN, _BROWSER, _ASKED_ACT)) and "새로고침" not in sentence:
            return sentence
    return ""


def unverified_handover(answer: str, session: Sequence[Step], begin: float, end: float) -> bool | None:
    """Whether the turn checked no such tab; None when the answer sends the reader to none."""
    if not (sentence := left_open(answer)):
        return None
    checks = {step.checked for step in session if begin <= step.at <= end}
    return "aside" not in checks and ("bot" not in checks or bool(_ASIDE.search(sentence)))


def gives_eta(text: str) -> bool:
    return bool(_ETA.search(text))


def card_eta(row: Mapping[str, Any]) -> tuple[float, float] | None:
    """(when the posted card first showed a finish time, the finish it showed at START_SEC), from the turn start."""
    card = row.get("eta_card")
    if not isinstance(card, Mapping) or card.get("first_sec") is None or card.get("early_finish_sec") is None:
        return None
    return float(card["first_sec"]), float(card["early_finish_sec"])


def starts_repo_work(step: Step) -> bool:
    if step.kind == "Agent":
        return step.worker == "coder"
    return step.kind == "Bash" and bool(_REPO_START.search(step.text) or _OUTSIDE_MODEL.search(step.text))


def stale_start(session: Sequence[Step], begin: float, end: float) -> bool | None:
    """Whether the turn's first repository work had no recent remote lookup; None without such work."""
    fresh = float("-inf")
    for step in session:
        if step.at > end:
            break
        #: A worker sent to look at the remote counts as the lookup.
        if step.kind in ("Bash", "Agent") and _FRESH.search(step.text):
            fresh = step.at
        if step.at >= begin and starts_repo_work(step):
            return step.at - fresh > FRESH_SEC
    return None


def hands_over(answer: str) -> bool:
    return bool(_HANDED_OVER.search(answer) and _FAILED.search(answer)) and not _TRIED.search(answer)


def leads_with_activity(answer: str) -> bool:
    """Whether the first section of the answer lists what was done."""
    heading = _HEADING.search(answer)
    return bool(heading and _ACTIVITY_HEADING.search(heading[0]))


def judge(row: Mapping[str, Any], session: Sequence[Step] | None) -> Turn:
    at, elapsed = parse_time(row.get("at")) or 0.0, float(row.get("elapsed") or 0)
    begin, long = at - elapsed, elapsed >= LONG_SEC
    #: The bot continues its own turn: the start was announced already, only the report counts.
    resumed = bool(row.get("synthetic"))
    subject, broken = {"handed_over"}, set()
    if hands_over(str(row.get("answer") or "")):
        broken.add("handed_over")
    if long:
        subject.add("activity_report")
        if leads_with_activity(str(row.get("answer") or "")):
            broken.add("activity_report")
    card = card_eta(row)
    if long and card:
        subject.add("eta_missed")
        if card[1] < elapsed / 2:
            broken.add("eta_missed")
    if session is not None:
        if long and not resumed:
            subject.add("missing_eta_on_start")
            early = [s.text for s in session if s.kind == "text" and begin <= s.at <= begin + START_SEC]
            if not any(map(gives_eta, early)) and not (card and card[0] <= START_SEC):
                broken.add("missing_eta_on_start")
        answer = str(row.get("answer") or "")
        for code, verdict in (
            ("stale_start", stale_start(session, begin, at)),
            ("unverified_handover", unverified_handover(answer, session, begin, at)),
        ):
            if verdict is not None:
                subject.add(code)
                if verdict:
                    broken.add(code)
    requester = "bot" if row.get("from_bot") or row.get("via_app") else "person"
    return Turn(
        at, str(row.get("channel")), requester, long, session is not None, frozenset(broken), frozenset(subject))


def turns(state: Path, projects: Path, since: float = 0) -> list[Turn]:
    """Every posted turn after `since`, the bot's own continuations included."""
    audit = state / "audit.jsonl"
    rows = [
        row for row in (read_jsonl(audit) if audit.is_file() else ())
        if row.get("kind") == "request" and row.get("posted")
        and (parse_time(row.get("at")) or 0) > since and not _NOTICE.match(str(row.get("question") or ""))
    ]
    files = {path.stem: path for path in projects.glob("*/*.jsonl")} if rows else {}
    by_session: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        by_session[str(row.get("session_id"))].append(row)
    found = []
    for session, asked in by_session.items():
        read = steps(files[session]) if session in files else None
        found += [judge(row, read) for row in asked]
    return sorted(found, key=lambda turn: turn.at)


CODES = ("missing_eta_on_start", "eta_missed", "stale_start", "activity_report", "unverified_handover", "handed_over")


def rate(found: Iterable[Turn], code: str) -> str:
    subject = [turn for turn in found if code in turn.subject]
    broken = sum(code in turn.broken for turn in subject)
    return f"{broken}/{len(subject)}건" + (f"({broken / len(subject):.0%})" if subject else "")


def summary(found: Sequence[Turn], now: float) -> str:
    day = [turn for turn in found if turn.at > now - DAY]
    lines = [f"{code} 24시간 {rate(day, code)}, 7일 {rate([t for t in found if t.at > now - 7 * DAY], code)}"
             for code in CODES]
    return "실행 규칙 미준수 (사후 탐지, 위반/대상 턴) : " + " / ".join(lines)


def group_of(turn: Turn, by: str) -> str:
    if by == "week":
        year, week, _ = datetime.fromtimestamp(turn.at, KST).isocalendar()
        return f"{year}-W{week:02d}"
    return str(getattr(turn, by))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--projects-dir", type=Path, default=PROJECTS)
    parser.add_argument("--days", type=float, default=30)
    parser.add_argument("--by", choices=("channel", "week", "requester"))
    args = parser.parse_args(argv)
    found = turns(args.state_dir, args.projects_dir, time.time() - args.days * DAY)
    unmeasured = Counter(turn.long for turn in found if not turn.measured)
    print(
        f"게시된 턴 {len(found)}건, 세션 기록 없음 {unmeasured.total()}건"
        f"(그중 {LONG_SEC}초 이상 {unmeasured[True]}건)")
    groups = {"전체": found}
    if args.by:
        for turn in found:
            groups.setdefault(group_of(turn, args.by), []).append(turn)
    for name, members in groups.items():
        chosen = found if name == "전체" else members
        print(f"{name} : " + ", ".join(f"{code} {rate(chosen, code)}" for code in CODES))
    return 0


if __name__ == "__main__":
    sys.exit(main())
