"""Audit-only check for "handed it to another bot" claims nothing backs.

Stops an answer from reporting a delegated task as handed off when the turn
never posted it anywhere. The delegation ledger (delegations.json) expires and
cannot serve as evidence, so the check reads the same turn's session transcript.

Only logs (audit kind ``handoff_claim_unbacked``); it never blocks a post.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from functools import lru_cache


@lru_cache(maxsize=8)
def _claim_pattern(bot_names: tuple[str, ...]) -> re.Pattern[str]:
    """A bot name (the profile's other_bot_names, or the generic word for bot)
    followed within 20 characters by a handoff verb."""
    names = "".join(re.escape(name) + "|" for name in bot_names)
    return re.compile(r"(" + names + r"봇)[^\n]{0,20}(넘겼|맡겼|위임했|전달했)")

#: A sentence containing any of these denies the handoff.
_NEGATION = re.compile(r"않|못\s?했|안\s?(넘|맡|위임|전달)")
_SENTENCE_SPLIT = re.compile(r"[.!?。\n]+")
SLACK_PERMALINK = "slack.com/archives"
POST_TOOL_MARK = "post_message"


def find_handoff_claim(body: str, bot_names: Sequence[str] = ()) -> str | None:
    """The first non-negated sentence claiming a handoff, or None."""
    pattern = _claim_pattern(tuple(bot_names))
    for sentence in _SENTENCE_SPLIT.split(body or ""):
        if pattern.search(sentence) and not _NEGATION.search(sentence):
            return sentence.strip()
    return None


def handoff_claim_unbacked(
    body: str, tool_names: Iterable[str] | None, bot_names: Sequence[str] = (),
) -> str | None:
    """The claiming sentence when the turn shows no Slack post, else None.

    ``tool_names`` is every tool the turn called; None means the transcript
    could not be read, which is not evidence either way, so nothing is flagged.
    """
    claim = find_handoff_claim(body, bot_names)
    if claim is None or tool_names is None:
        return None
    if SLACK_PERMALINK in (body or ""):
        return None
    if any(POST_TOOL_MARK in name for name in tool_names):
        return None
    return claim
