"""Decides what kind of message a Slack event represents.

Centralizing this here means there's exactly one place to update the
accepted subtype list, so a file-attached message cannot count as new
human input on one path and not on another.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: Subtypes that still count as new human input despite carrying one.
#: `file_share` is a message with an attached file; `thread_broadcast` is a
#: thread reply also sent to the channel -- the same person talking, not a
#: new kind of event.
HUMAN_SUBTYPES = frozenset({"file_share", "thread_broadcast"})


class MessageKind:
    def __init__(self, human_subtypes: frozenset[str] = HUMAN_SUBTYPES) -> None:
        self._human_subtypes = human_subtypes

    def is_human(self, msg: Mapping[str, Any]) -> bool:
        """Whether this is new human input (not this bot, not a rejected subtype)."""
        if msg.get("bot_id"):
            return False
        subtype = msg.get("subtype")
        return not subtype or subtype in self._human_subtypes

    def is_transcribable(self, msg: Mapping[str, Any]) -> bool:
        """Whether this belongs in a transcript. Includes bot replies
        — without them, it's unclear what a message was replying to.
        """
        return bool(msg.get("bot_id")) or self.is_human(msg)
