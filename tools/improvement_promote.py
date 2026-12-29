"""Which working rules broke often enough in the last day to be filed without waiting for their rank.

A rule is over its limit when at least MIN_SUBJECT turns could have broken it, MIN_BROKEN did and that is
MIN_RATE of them. Unfounded cautions have no denominator, so MIN_CAVEATS sentences in a day is the limit.
improvement_rank.py prints and files them.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from answer_caveats import posted_findings
from issue_closure import CLOSING_RULE
from turn_conduct import CODES, turns

DAY = 86400
MIN_SUBJECT = 3
MIN_BROKEN = 2
MIN_RATE = 0.2
MIN_CAVEATS = 3
#: All kinds of caution count together: one instruction change is the fix for all of them.
CAVEATS = "answer_caveat/all"
#: A cause closed without a fix, or filed and not settled, may be filed again after this long.
HOLD_SEC = 7 * DAY
_SETTLED = frozenset({"merged", "kept"})
_HELD = frozenset({"filed", "rejected"})


@dataclass(frozen=True)
class Breach:
    cause: str
    broken: int
    #: Turns that could have broken the rule; 0 for cautions, which have no denominator.
    subject: int
    detail: str = ""

    @property
    def seen(self) -> str:
        if not self.subject:
            return f"{self.broken}건"
        return f"{self.broken}/{self.subject}건({self.broken / self.subject:.0%})"


def matches(cause: str, event_cause: str) -> bool:
    """Whether an event counts for `cause`; "group/all" stands for every cause of the group."""
    group, _, name = cause.partition("/")
    return event_cause.partition("/")[0] == group if name == "all" else event_cause == cause


def over_limit(broken: int, subject: int) -> bool:
    return subject >= MIN_SUBJECT and broken >= MIN_BROKEN and broken / subject >= MIN_RATE


def last_row(cause: str, ledger: Sequence[Mapping[str, Any]], statuses: frozenset[str]) -> Mapping[str, Any] | None:
    return next((r for r in reversed(ledger) if r.get("cause") == cause and r.get("status") in statuses), None)


def counted_from(cause: str, ledger: Sequence[Mapping[str, Any]], now: float) -> float:
    """The last day, without the turns before the latest merged fix of the cause."""
    fix = last_row(cause, ledger, _SETTLED)
    return max(now - DAY, float(fix["at"]) if fix else 0.0)


def breaches(state: Path, projects: Path, ledger: Sequence[Mapping[str, Any]], now: float) -> list[Breach]:
    day = turns(state, projects, now - DAY)
    found = []
    for rule in CODES:
        since = counted_from(f"{rule}/turn", ledger, now)
        subject = [turn for turn in day if rule in turn.subject and since < turn.at <= now]
        broken = sum(rule in turn.broken for turn in subject)
        if over_limit(broken, len(subject)):
            found.append(Breach(f"{rule}/turn", broken, len(subject)))
    since = counted_from(CAVEATS, ledger, now)
    # A sentence caught by several kinds is one caution, listed under the first kind.
    sentences = {(f.key, f.sentence): f.code for f in reversed(posted_findings(state, since)) if f.at <= now}
    kinds = Counter(sentences.values())
    if kinds.total() >= MIN_CAVEATS:
        found.append(Breach(
            CAVEATS, kinds.total(), 0, ", ".join(f"{kind} {count}건" for kind, count in kinds.most_common())))
    return found


def promotable(found: Iterable[Breach], ledger: Sequence[Mapping[str, Any]], now: float) -> list[Breach]:
    """Without the causes whose issue is still being worked on or was closed lately."""
    def waits(cause: str) -> bool:
        last = last_row(cause, ledger, _SETTLED | _HELD | {"revert_filed"})
        if last is None or last["status"] in _SETTLED:
            return False
        return last["status"] == "revert_filed" or now - float(last.get("at") or 0) < HOLD_SEC

    return [breach for breach in found if not waits(breach.cause)]


def promotion_body(breach: Breach, rejected: Sequence[str] = ()) -> str:
    """Codes and counts only: the repository is public."""
    limit = (f"대상 {MIN_SUBJECT}건 이상, 위반 {MIN_BROKEN}건 이상, 위반율 {MIN_RATE:.0%} 이상"
             if breach.subject else f"24시간 {MIN_CAVEATS}건 이상")
    fixed = ("답이나 화면이 만들어지는 경로를 고치고, 수정 전 실패하고 수정 후 통과하는 시험이 있음. "
             "지침 문장만 더한 것은 충족이 아님")
    return "\n".join([
        "## 목적",
        f"24시간 집계가 승격 기준을 넘은 실행 규칙 `{breach.cause}` 의 위반을 줄인다. 상위 이슈 #1156.",
        "",
        "## 성공 기준 (DoD)",
        "- [ ] 위반한 턴의 기록으로 원인을 확인해 댓글에 남김",
        f"- [ ] {fixed}",
        f"- [ ] {CLOSING_RULE}",
        "",
        "## 예상 범위",
        "이 규칙을 지키게 하는 최소 수정. 턴을 거부하거나 답을 다시 쓰게 하는 가드 추가와 평가·측정 도구 변경은 제외",
        "",
        "## 관측",
        f"- 24시간 {breach.seen}" + (f": {breach.detail}" if breach.detail else ""),
        f"- 승격 기준: {limit}",
        "",
        *(["## 채택하지 않은 안", *rejected, ""] if rejected else []),
        "등록: 개선 후보 순위(임계값 초과 자동 승격)",
    ])
