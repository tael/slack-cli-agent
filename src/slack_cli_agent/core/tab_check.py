"""Puts what the turn saw of a browser tab under an answer that sends the reader to that tab.

An answer that says a tab was left open is posted with the check the turn made, or with the
fact that it made none. Nothing is refused or rewritten. tools/turn_conduct.py counts the
same sentences and checks after the fact.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .timezones import KST

log = logging.getLogger(__name__)

#: What tools/aside_tab.py prints before its JSON once the page is on the owner's screen.
SHOWN = "TAB_SHOWN"
ASIDE = "aside"
BOT = "bot"

#: Quoted words are someone else's, and a line about a tab the reader opened asks for a reload.
_QUOTED = re.compile(r"[\"“「][^\"”」\n]*[\"”」]|`[^`\n]*`|^\s*(?:>|&gt;).*", re.MULTILINE)
_LEFT_OPEN = re.compile(r"(?:열어|띄워) ?(?:둔|뒀|두었|놓은|놨|놓았)|열려 ?있(?:고|음|으니|어|습니다)")
_BROWSER = re.compile(r"탭|창|화면|브라우저|어사이드|플레이라이트|크롬|Aside", re.IGNORECASE)
_ASKED_ACT = re.compile(r"로그인|입력|누르|눌러|클릭|승인|인증|결제|등록|선택")
_ASIDE = re.compile(r"어사이드|\bAside\b", re.IGNORECASE)
_SHOWN = re.compile(rf"^{SHOWN} (\{{.*)", re.MULTILINE)
#: The bot's own browser keeps its tabs, so reading the page or sharing it by link is the check there.
_BOT_BROWSER = re.compile(r"(?:\$B|browser\.mjs\"?) (?:handover|snapshot|screenshot|status)\b")
_LINK = re.compile(r"https?://")


@dataclass(frozen=True)
class TabCheck:
    kind: str
    at: float
    #: Title and address, for the owner's own browser.
    page: str = ""


def left_open(answer: str) -> str:
    """The first sentence that sends the reader to a tab the bot left open."""
    for sentence in re.split(r"\n|(?<=[.!?])\s+", _QUOTED.sub("", answer)):
        if all(p.search(sentence) for p in (_LEFT_OPEN, _BROWSER, _ASKED_ACT)) and "새로고침" not in sentence:
            return sentence
    return ""


def names_aside(sentence: str) -> bool:
    return bool(_ASIDE.search(sentence))


def runs_bot_browser(command: str) -> bool:
    return bool(_BOT_BROWSER.search(command))


def shown_page(result: str) -> str | None:
    """The page a tool result shows on the owner's screen, None when it shows none."""
    found = _SHOWN.search(result)
    if found is None:
        return None
    try:
        page = json.loads(found[1])
        return " · ".join(str(page[key]) for key in ("title", "url") if page.get(key))
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""


def result_text(block: dict[str, Any]) -> str:
    given = block.get("content")
    if isinstance(given, str):
        return given
    return "\n".join(str(part.get("text") or "") for part in given or () if isinstance(part, dict))


def checks(transcript: Path, since: float) -> Iterator[TabCheck]:
    """The tab checks of a transcript that came back after `since`, oldest first."""
    commands: dict[str, str] = {}
    with transcript.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if '"tool_use' not in line and '"tool_result"' not in line:
                continue
            try:
                row = json.loads(line)
                at = datetime.fromisoformat(row["timestamp"]).timestamp()
                blocks = row["message"]["content"]
            except (ValueError, KeyError, TypeError):
                continue
            if at < since or not isinstance(blocks, list):
                continue
            for block in blocks:
                if block.get("type") == "tool_use":
                    commands[str(block.get("id"))] = str((block.get("input") or {}).get("command") or "")
                elif block.get("type") == "tool_result" and not block.get("is_error"):
                    page = shown_page(result_text(block))
                    if page is not None:
                        yield TabCheck(ASIDE, at, page)
                    elif runs_bot_browser(commands.get(str(block.get("tool_use_id")), "")):
                        yield TabCheck(BOT, at)


def with_tab_check(answer: str, transcript: Callable[[], Path | None], since: float) -> str:
    """`answer` with the turn's last check of the tab it names, or with a line that says there was none.

    `transcript` is called only for an answer that names a tab.
    """
    sentence = left_open(answer)
    if not sentence:
        return answer
    try:
        path = transcript()
        if path is None:
            return answer
        made = [c for c in checks(path, since) if c.kind == ASIDE or not names_aside(sentence)]
    except OSError as exc:
        log.warning("탭 확인 기록 읽기 실패 : %s", exc)
        return answer
    if made:
        last = made[-1]
        seen = "봇 브라우저에서 열린 것을 확인함"
        if last.kind == ASIDE:
            seen = f"어사이드 화면에 표시됨 · {last.page}".rstrip(" ·")
        note = f"{datetime.fromtimestamp(last.at, KST):%H:%M} {seen}"
    else:
        way = "위 링크로 열면 됨" if _LINK.search(answer) else "직통 링크 안내가 빠져 있음"
        note = f"확인 기록 없음. 탭이 보이지 않을 수 있고, {way}"
    return f"{answer.rstrip()}\n\n탭 확인 : {note}"
