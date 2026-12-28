"""Switch for the gemini worker (agy CLI). Off by default: shadow first."""

from __future__ import annotations

import os
from collections.abc import Mapping

ENABLED_ENV = "SCA_GEMINI_WORKER"
WORKER_NAME = "gemini"
AGY_BINARY = "/opt/homebrew/bin/agy"
AGY_BINARY_ENV = "SCA_AGY_BINARY"

#: Limit of a run a lookup worker waits on. Under the worker's own cap
#: (guard/pretool/worker_wait_cap.WORKER_WAIT_SEC; a test pins the two), so the
#: run ends with an answer or a fallback marker instead of being killed.
BRIEF_TIMEOUT_SEC = 70
BRIEF_EFFORT = "low"

_ON = frozenset({"1", "true", "yes", "on"})


def enabled(env: Mapping[str, str] | None = None) -> bool:
    """True only when the bot process env turns the worker on."""
    source = os.environ if env is None else env
    return str(source.get(ENABLED_ENV, "")).strip().lower() in _ON
