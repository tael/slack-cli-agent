"""The marker that splits a custom system prompt into a cached and a per-turn part."""

from __future__ import annotations

import re

#: Claude Code's marker between the cached and the per-turn part of a custom
#: system prompt. Honoured only with --system-prompt; with
#: --append-system-prompt the marker reaches the model as plain text.
CACHE_BOUNDARY = "__SYSTEM_PROMPT_DYNAMIC_BOUNDARY__"
_CACHE_BOUNDARY_LINE = re.compile(r"\n*" + re.escape(CACHE_BOUNDARY) + r"\n*")


def strip_cache_boundary(text: str) -> str:
    """The prompt without CACHE_BOUNDARY, for an engine that would show the
    marker to the model as plain text. The two parts it separated stay
    apart by one blank line."""
    if CACHE_BOUNDARY not in text:
        return text
    return _CACHE_BOUNDARY_LINE.sub("\n\n", text).rstrip("\n")
