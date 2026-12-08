"""Picks the group of MCP servers attached to a turn from the request text.

Each attached MCP server puts its whole tool definition into every call's
context. Owner turns have a wildcard allowlist, so allowlist-based filtering
does not shrink them; routing by request kind happens here.

Profile settings.mcp_routing shape:

    {
      "always": ["slack", "local-rag"],
      "groups": {
        "data": {"when": ["snowflake", "re:\\bsql\\b"], "servers": ["snowflake"]}
      },
      "fallback": "all"
    }

- A "when" entry is a case-insensitive substring; a "re:" prefix makes it a regex.
- If no group matches (classification unsure), "fallback" applies: "all" (the
  default) attaches everything, "always" attaches only the always group.
- A resumed turn keeps attaching the servers the session attached earlier, and
  all of them if the earlier turn attached all, so servers named by tool calls
  in the history do not disappear.
- Missing or malformed settings give None (attach everything, as before).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any

logger = logging.getLogger(__name__)

#: Marker in SessionRecord.mcp_servers meaning "all servers attached".
ALL_SERVERS = "*"
REGEX_PREFIX = "re:"


def _names(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Iterable):
        return [str(v) for v in value if str(v)]
    return []


def _matches(pattern: str, text: str) -> bool:
    if pattern.startswith(REGEX_PREFIX):
        try:
            return re.search(pattern[len(REGEX_PREFIX):], text, re.IGNORECASE) is not None
        except re.error:
            logger.warning("mcp_routing 정규식이 잘못됐다: %r", pattern)
            return False
    return pattern.casefold() in text.casefold()


def decode_servers(stored: str) -> frozenset[str] | None:
    if stored.strip() == ALL_SERVERS:
        return None
    return frozenset(s.strip() for s in stored.split(",") if s.strip())


def encode_servers(selection: frozenset[str] | None) -> str:
    return ALL_SERVERS if selection is None else ",".join(sorted(selection))


def select_mcp_servers(
    routing: Mapping[str, Any] | None, text: str, previous: str = "",
) -> frozenset[str] | None:
    if not isinstance(routing, Mapping) or not routing:
        return None
    groups = routing.get("groups")
    if not isinstance(groups, Mapping):
        return None
    earlier = decode_servers(previous)
    if earlier is None:
        return None
    always = set(_names(routing.get("always", ())))
    matched = False
    chosen: set[str] = set()
    for group in groups.values():
        if not isinstance(group, Mapping):
            continue
        if any(_matches(p, text) for p in _names(group.get("when", ()))):
            matched = True
            chosen.update(_names(group.get("servers", ())))
    if not matched:
        fallback = str(routing.get("fallback", "all"))
        if fallback != "always":
            return None
    return frozenset(always | chosen | set(earlier))
