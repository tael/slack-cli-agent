"""The current utterance inside a request prompt, and whether it plainly asks for heavier work.

Standard library only.
"""

from __future__ import annotations

import re

#: Any of these in the request means work beyond a quick lookup.
HEAVY_WORDS = ("원인", "RCA", "설계", "구현", "PR", "배포", "결제", "삭제", "발송")
#: Latin words match on a word boundary so "prestart" and "pre-push" do not hit "PR".
_HEAVY = re.compile(
    "|".join(
        rf"(?<![A-Za-z0-9_]){re.escape(w)}(?![A-Za-z0-9_])" if w.isascii() else re.escape(w) for w in HEAVY_WORDS
    ),
    re.IGNORECASE,
)
#: A numbered ask: "1." "2)" "(3)" at a line start or after a space.
_NUMBERED = re.compile(r"(?:^|\s)\(?(\d{1,2})[.)]\s", re.MULTILINE)
#: The head line of a conversation message, "[time speaker -> called]" (slack/transcript.transcript_head).
_MESSAGE_HEAD = re.compile(r"^\[[^\]\n]* -> [^\]\n]*\]\s*$", re.MULTILINE)


def current_request(prompt: str) -> str:
    """The text after the last message head, i.e. the current utterance without
    the channel history before it. The whole prompt when there is no head."""
    heads = list(_MESSAGE_HEAD.finditer(prompt))
    return prompt[heads[-1].end() :].strip() if heads else prompt


def asks_heavy_work(request: str) -> bool:
    """The request names a heavy kind of work or numbers two or more asks."""
    text = request or ""
    return bool(_HEAVY.search(text)) or len({m.group(1) for m in _NUMBERED.finditer(text)}) >= 2
