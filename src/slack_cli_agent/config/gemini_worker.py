"""Switch for the gemini worker (agy CLI). Off by default: shadow first."""

from __future__ import annotations

import os
from collections.abc import Mapping

ENABLED_ENV = "SCA_GEMINI_WORKER"
WORKER_NAME = "gemini"
AGY_BINARY = "/opt/homebrew/bin/agy"
AGY_BINARY_ENV = "SCA_AGY_BINARY"

_ON = frozenset({"1", "true", "yes", "on"})


def enabled(env: Mapping[str, str] | None = None) -> bool:
    """True only when the bot process env turns the worker on."""
    source = os.environ if env is None else env
    return str(source.get(ENABLED_ENV, "")).strip().lower() in _ON
