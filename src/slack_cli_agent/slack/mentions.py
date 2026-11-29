"""Mention markup helpers: who a message called, and this bot's own mention.

Message bodies keep Slack's markup as sent. Who was called is named in the
transcript head instead (CalledNames): a body with names put in makes the
model copy the bare name into its reply, which neither links nor notifies.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

#: User and group mention markup, with or without the trailing display name.
#: One pass over the text: substituting in two passes would let a resolved
#: name that happens to contain markup be rewritten a second time.
MENTION = re.compile(r"<(@|!subteam\^)([A-Z0-9]+)(?:\|([^>]*))?>")

_GROUP_MARK = "!subteam^"

#: <!here>, <!channel>, <!everyone>. These call people the mention markup
#: never names, so the transcript head is the only place they show up.
BROADCAST = re.compile(r"<!(here|channel|everyone)(?:\|[^>]*)?>")

BROADCAST_NAMES = {"here": "이 자리 모두"}
BROADCAST_DEFAULT = "채널 모두"

#: Fallback for an unresolved identity. Only the leading mention: on the
#: events this runs on, that position is this bot. Removing every mention
#: would throw away who else was called.
_LEADING_MENTION = re.compile(r"^\s*<@[^>\s]+>")


def resolve_name(resolver: Callable[[str], str] | None, key: str) -> str:
    """A failed lookup leaves the markup, it does not fail the request."""
    if resolver is None:
        return ""
    try:
        return (resolver(key) or "").strip()
    except Exception:  # noqa: BLE001 - see docstring
        return ""


class SelfMentionStripper:
    """Removes this bot's own mention from an incoming message.

    Other people's mentions are kept as markup; the transcript head names
    who they call.

    An unresolved identity falls back to removing the leading mention only:
    this text is what the admin router matches, and a leading `<@U...>` stops
    every admin command. Mentions further in keep their markup.
    """

    def __init__(self, identity: Any) -> None:
        self._identity = identity

    def remove_self(self, text: str) -> str:
        if not text:
            return text
        return self._pattern().sub("", text).strip()

    def _pattern(self) -> re.Pattern[str]:
        """Built from the id itself rather than from MENTION: an id that the
        general pattern does not match would leave this bot's own mention in
        the body, and no admin command would match it."""
        user_id = self._self_user_id()
        if not user_id:
            return _LEADING_MENTION
        return re.compile(rf"<@{re.escape(user_id)}(?:\|[^>]*)?>")

    def _self_user_id(self) -> str:
        try:
            return str(self._identity.user_id or "")
        except Exception:  # noqa: BLE001 - a lookup failure falls back to removing every mention
            return ""


class CalledNames:
    """Collects who a message called, for the transcript head.

    The body itself stays as Slack sent it. Substituting names into it makes
    the model copy that form into its own reply, and a bare name does not
    link -- the person called never finds out. The direction goes in the line
    head instead: `[time speaker -> called]`.
    """

    def __init__(
        self,
        name_resolver: Callable[[str], str],
        group_resolver: Callable[[str], str] | None = None,
    ) -> None:
        self._name = name_resolver
        self._group = group_resolver

    def called_in(self, text: str) -> tuple[str, ...]:
        """Deduplicates by who was called, not by the name shown. Two people
        who share a display name are two people, and `<!channel>` next to
        `<!everyone>` is two calls."""
        if not text:
            return ()
        users: list[tuple[str, str]] = []
        groups: list[tuple[str, str]] = []
        for match in MENTION.finditer(text):
            key = match.group(2)
            if match.group(1) == _GROUP_MARK:
                # The handle written into the markup is the fallback when the
                # group lookup fails.
                name = (resolve_name(self._group, key) or (match.group(3) or "")).strip().lstrip("@")
                groups.append((key, f"@{name} 그룹" if name else ""))
            else:
                users.append((key, resolve_name(self._name, key)))
        broadcasts = [
            (word, BROADCAST_NAMES.get(word, BROADCAST_DEFAULT))
            for word in (m.group(1) for m in BROADCAST.finditer(text))
        ]

        found: list[str] = []
        seen: set[str] = set()
        for key, name in users + groups + broadcasts:
            if name and key not in seen:
                seen.add(key)
                found.append(name)
        return tuple(found)
