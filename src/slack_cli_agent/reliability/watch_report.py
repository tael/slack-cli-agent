"""Text of the watch reports the runner writes itself."""

from __future__ import annotations

import re

from .watchresult import WatchOutcome

_TITLE_SEP = " | "
_TITLE_MAX = 40
_WORK_MAX = 80
_REMAINING_MAX = 200

_MARKER_RE = re.compile(r"\[\[[^\[\]]*\]\]")
_WORK_RE = re.compile(r"^작업\**\s*[::]\s*(.*)$")
_REMAINING_RE = re.compile(r"^(?:남은 일|미충족)\**\s*[::]\s*(.*)$")
_UNMET_RE = re.compile(r"미충족|미반영|반영되지 않|남은 (?:일|조건)|아직")


def watch_title(condition: str) -> str:
    """The public title of a `title | condition` watch, or "". A backtick means
    the separator is likely a shell pipe inside a command."""
    head, sep, _ = condition.partition(_TITLE_SEP)
    head = head.strip()
    if not sep or len(head) > _TITLE_MAX or "\n" in head or "`" in head:
        return ""
    return _MARKER_RE.sub("", head).strip()


def still_detail(still_body: str) -> tuple[str, str]:
    """(work, remaining) of a still reply, either one empty when not said. A
    reply without the labels falls back to its first line naming what is unmet."""
    work = ""
    remaining: list[str] = []
    fallback = ""
    for raw in _MARKER_RE.sub("", still_body).splitlines():
        line = raw.strip().lstrip("-*>• ").strip()
        if found := _WORK_RE.match(line):
            work = work or found[1].strip()
        elif found := _REMAINING_RE.match(line):
            if found[1].strip():
                remaining.append(found[1].strip())
        elif not fallback and _UNMET_RE.search(line):
            fallback = line
    return work[:_WORK_MAX], ("; ".join(remaining) or fallback)[:_REMAINING_MAX]


def progress_report(work: str, remaining: str, next_shown: str, *, last: bool = False) -> str:
    """Omits job.condition: it can carry pulled-in thread or file content. The
    title is the one exception, being written to be posted."""
    text = "진행 중입니다."
    if work:
        text += f" 작업 : {work}"
    if remaining:
        text += f"\n남은 일 : {remaining}"
    if not work and not remaining:
        text += " 지켜보던 작업이 약속한 확인 시각까지 끝나지 않았습니다."
    if last:
        return text + "\n중간 보고는 이번이 마지막이고, 끝나면 완료 보고를 올립니다."
    return text + f"\n다음 확인은 {next_shown} 입니다."


def bare_done_report(outcome: WatchOutcome = WatchOutcome.UNKNOWN, title: str = "") -> str:
    """Deliberately omits job.condition. The condition can carry content pulled
    from a linked thread or a file, and this goes to a channel thread — unlike
    the give-up report, which goes to the owner alone. The title is the one
    exception, being written to be posted.

    A failed exit with an empty report would otherwise read as success.
    """
    header = (
        "*지켜보던 작업이 실패로 끝났습니다*"
        if outcome is WatchOutcome.FAILED
        else "*지켜보던 작업이 끝났습니다*"
    )
    if title:
        header += f"\n작업 : {title}"
    return (
        f"{header}\n\n"
        "확인 응답에 내용이 없어 결과를 옮기지 못했습니다. 직접 확인이 필요합니다."
    )
