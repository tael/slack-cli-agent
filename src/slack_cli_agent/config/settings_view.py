"""Runtime settings `profile get` may read, never write.

Only behaviour and performance toggles belong here: no secret, permission,
path, id or command string. A value is printed only when it has the listed
shape, so free text typed into a listed key is never echoed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..auth.policy import EFFORT_LEVELS
from ..core.errors import ConfigError
from ..guard.finish_review import PLAN_OUTPUT_MODES
from ..guard.plan_start import REFINE_MODES as PLAN_REFINE_MODES
from .profile_edit import load_data
from .settings import RuntimeSettings

PREFIX = "settings."


def _flag(value: Any) -> bool:
    return isinstance(value, bool)


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _one_of(*allowed: str) -> Callable[[Any], bool]:
    return lambda value: isinstance(value, str) and value in ("", *allowed)


READABLE_SETTINGS: Mapping[str, Callable[[Any], bool]] = {
    "plan_flow": _flag,
    "plan_gate_responses": _number,
    "plan_intake": _flag,
    "plan_intake_inject": _flag,
    "plan_intake_check": _flag,
    "plan_intake_schema": _number,
    "plan_output_check": _one_of(*PLAN_OUTPUT_MODES),
    "plan_refine": _one_of(*PLAN_REFINE_MODES),
    "plan_steps": _flag,
    "plan_prestart": _flag,
    "plan_prestart_wait": _flag,
    "plan_effort": _one_of(*EFFORT_LEVELS),
    "lite_open": _flag,
    "intake_ack": _flag,
    "intake_ack_after_sec": _number,
    "main_ack": _flag,
    "fast_ack": _flag,
    "fast_ack_timeout_sec": _number,
    "fast_ack_min_chars": _number,
    "mid_turn_steering": _flag,
    "greeting_fast_path": _flag,
    "main_direct_reads": _flag,
}


def readable_name(dotted: str) -> str | None:
    """The setting name when `dotted` is exactly one listed `settings.<name>`."""
    name = dotted.removeprefix(PREFIX)
    return name if dotted.startswith(PREFIX) and name in READABLE_SETTINGS else None


@dataclass(frozen=True)
class SettingValue:
    value: Any
    from_profile: bool


def read_setting(path: Path, name: str) -> SettingValue:
    block = load_data(path).get("settings")
    block = block if isinstance(block, Mapping) else {}
    value = block[name] if name in block else getattr(RuntimeSettings(), name)
    if not READABLE_SETTINGS[name](value):
        raise ConfigError(f"{PREFIX}{name} 값의 형식이 허용 범위 밖이라 표시하지 않는다")
    return SettingValue(value, name in block)
