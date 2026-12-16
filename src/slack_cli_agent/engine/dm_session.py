"""The profile option that lets an engine run owner DM turns as an interactive session."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

log = logging.getLogger(__name__)

DM_SESSION_OPTION = "dm_session"
DM_SESSION_INTERACTIVE = "interactive"

_warned: set[tuple[str, str]] = set()


def dm_session_enabled(options: Mapping[str, Any], profile_name: str) -> bool:
    """True only for the exact string "interactive". A missing option is off
    silently; any other value is off and logged once per profile and value."""
    if DM_SESSION_OPTION not in options:
        return False
    value = options[DM_SESSION_OPTION]
    if isinstance(value, str) and value == DM_SESSION_INTERACTIVE:
        return True
    key = (profile_name, repr(value))
    if key not in _warned:
        _warned.add(key)
        log.warning(
            "프로필 %s 의 primary_engine.options.%s 값 %r 은 허용값이 아니라 무시합니다 (허용: %r)",
            profile_name, DM_SESSION_OPTION, value, DM_SESSION_INTERACTIVE,
        )
    return False
