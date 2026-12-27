"""Query router: tells a one-line concept question (fast path) from everything else (deep path).

Standard library only.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard import request_text as text_rules

FAST = "fast"
DEEP = "deep"

MAX_REQUEST_CHARS = 120

_QUESTION = re.compile(r"\?|뭐|무엇|뭔가|어떻게|왜|차이|개념|의미|설명|알려|활용|쓰나|인가요|인지")
#: Verbs that ask for work on files, the web or the repo; a concept question has none.
_WORK = re.compile(
    r"찾아|조회|검색|분석|비교|조사|리서치|확인해|만들|수정|고쳐|추가|읽어|정리해|요약|스레드|채널|https?://|`"
)
#: Progress and defect questions need the real state looked up.
_STATE = re.compile(
    r"(?:했|해\s?봤|하고\s?있|되고\s?있|됐|되었|해\s?놨)(?:나|니|냐|어|습니까)|반영"
    r"|잘못|(?<![가-힣])안\s?(?:되|돼|됨|됐|된)|오류|에러|버그|실패|고장|깨[졌진지]|멈[췄춘춤]|이상(?:해|한|하)"
)


def request_text(records: Sequence[Mapping[str, Any]]) -> str:
    """Current utterance of the last human input, without channel history."""
    text = ""
    for record in records:
        if not hookkit.is_human_input(record):
            continue
        content = hookkit.message_content(record)
        if isinstance(content, list):
            content = next(
                (str(b.get("text") or "") for b in content if isinstance(b, Mapping) and b.get("type") == "text"), "",
            )
        text = str(content or "")
    return text_rules.current_request(text).strip()


def classify(text: str) -> str:
    """FAST for a short single-line concept question, DEEP otherwise."""
    if not text or len(text) > MAX_REQUEST_CHARS or "\n" in text:
        return DEEP
    if text_rules.asks_heavy_work(text) or _WORK.search(text) or _STATE.search(text):
        return DEEP
    return FAST if _QUESTION.search(text) else DEEP
