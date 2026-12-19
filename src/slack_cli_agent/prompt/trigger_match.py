"""Matching of a knowledge document's `when:` words against a request."""

from __future__ import annotations

import re
from functools import lru_cache

#: What may follow a Korean trigger inside one eojeol (particles, endings). Anything else
#: means the trigger is only part of a longer word (a longer noun is not its stem).
TRIGGER_TAILS = (
    "을", "를", "이", "가", "은", "는", "도", "에", "의", "로", "으로", "와", "과", "랑", "만",
    "까지", "부터", "에서", "해", "해줘", "해서", "하고", "했", "했어", "했다", "하는", "한",
    "할", "이야", "이다", "좀", "요",
    "줘", "봐", "서", "보", "볼", "면", "하면", "나", "고", "지",
)
_TAIL_CHAIN = re.compile("(?:" + "|".join(sorted(map(re.escape, TRIGGER_TAILS), key=len, reverse=True)) + ")+")
_WORD = re.compile(r"[^\W_]+")
_ASCII_TRIGGER = re.compile(r"[a-z0-9_.+#/-]+")


def words(low: str) -> list[str]:
    """The request split into eojeol at whitespace and punctuation."""
    return _WORD.findall(low)


@lru_cache(maxsize=512)
def _ascii_pattern(trigger: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9_]){re.escape(trigger)}(?![a-z0-9_])")


def trigger_matches(trigger: str, low: str, tokens: list[str] | None = None) -> bool:
    """True when `trigger` (lowercase) is in `low` (the lowercased request) by the rule:
    a trigger with a space is a plain substring; an ASCII one needs word boundaries;
    any other must open an eojeol whose rest is empty or only particles and endings."""
    if not trigger:
        return False
    if " " in trigger:
        return trigger in low
    if _ASCII_TRIGGER.fullmatch(trigger):
        return _ascii_pattern(trigger).search(low) is not None
    for token in words(low) if tokens is None else tokens:
        if token.startswith(trigger):
            tail = token[len(trigger):]
            if not tail or _TAIL_CHAIN.fullmatch(tail):
                return True
    return False


def any_trigger_matches(triggers: list[str], low: str) -> bool:
    tokens = words(low)
    return any(trigger_matches(t, low, tokens) for t in triggers)
