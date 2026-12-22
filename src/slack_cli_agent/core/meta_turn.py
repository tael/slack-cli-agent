"""Detects a turn that only comments on the previous turn's work.

Such a turn (a reproach or feedback on how the last answer was reached) needs
no lookup: the earlier turn in the thread already holds everything the answer
can say. The pipeline runs it with no tools, in one engine call.
"""

from __future__ import annotations

import re
from typing import Any

#: Longer text carries a task of its own, so it never counts as a comment.
META_TURN_MAX_CHARS = 40

_MENTION_RE = re.compile(r"<[@!#][^>]*>")
_NON_COMMENT_RE = re.compile(
    r"https?://|`|해\s*줘|해\s*주세요|해라|하세요|고쳐|수정|만들|찾아|확인해|알려|조회|검색|돌려|보내|올려|삭제|지워"
)
_COMMENT_RES = tuple(
    re.compile(pattern)
    for pattern in (
        r"그렇게\s*(찾|하|했|한|보|돌리|쓰|검색|조회)",
        r"왜\s*(그렇게|이렇게|또)\s*(오래|느리|많이|했|하|찾|돌|쓰|검색)",
        r"(너무|왜\s*이렇게)\s*(오래|느려|느리)",
        r"토큰.{0,8}(낭비|많이|펑펑)",
        r"(잘못|틀렸|틀린|엉망|한심|답답)",
        r"뭐\s*하는\s*거",
        r"(이게|그게)\s*(최선|맞)",
    )
)

META_TURN_NOTE = (
    "[이번 메시지는 직전 작업 방식에 대한 피드백이나 질책입니다. 도구를 쓰지 않고, "
    "위 스레드 기록에 있는 직전 실행 내용만으로 짧게 답합니다. 무엇을 왜 그렇게 했는지, "
    "무엇이 잘못이었는지, 다음엔 어떻게 바꿀지를 적고 새로 조사하지 않습니다.]"
)


def is_meta_turn(text: str) -> bool:
    body = _MENTION_RE.sub("", text).strip()
    if not body or len(body) > META_TURN_MAX_CHARS or _NON_COMMENT_RE.search(body):
        return False
    return any(pattern.search(body) for pattern in _COMMENT_RES)


def meta_turn_for(ctx: Any, decision: Any) -> bool:
    """A human comment inside an ongoing thread; the first message of a thread never counts."""
    return not ctx.from_bot and (decision.resume or ctx.thread_ts != ctx.ts) and is_meta_turn(ctx.text)
