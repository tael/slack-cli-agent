"""Slack event text restored to a repostable form, in one place so callers cannot diverge."""

from __future__ import annotations

import html
import re

_LINK_LABEL = re.compile(r"<([^<>|]+)\|([^<>]+)>")
_BRACKET = re.compile(r"<([^<>]+)>")


def clean_excerpt(text: str | None) -> str | None:
    # Slack's event API HTML-escapes text and already-rendered links come
    # as `<url|label>`; re-pasting that verbatim would double-wrap in
    # angle brackets. Unescape entities, keep only the link label, and
    # strip remaining brackets until nothing changes.
    if not text:
        return text
    out = html.unescape(text)
    out = _LINK_LABEL.sub(r"\2", out)
    prev = None
    while prev != out:
        prev = out
        out = _BRACKET.sub(r"\1", out)
    return out
