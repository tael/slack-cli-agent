"""Payment-guard settings as the hooks see them: names of what to protect, none built in.

The bot reads ``settings.payment_guard`` from its profile and passes it to every hook as
the JSON in ``SCA_PAYMENT_GUARD`` (core/pipeline_env). The hooks that enforce payment
rules (guard/pretool/payment_secret_guard, guard/plan_steps) read it back here. The repo
names no service, keychain item, command or path of its own.

Keys (all optional lists of strings):

* ``protected_paths``: substrings of file or directory names only the owner may touch.
* ``protected_keychain_services``: keychain service names no command may name.
* ``gated_commands``: skill commands that move money; they run only inside an approved
  plan step that carries a full order spec, and never with a changed environment.
* ``env_override_names``: regex patterns of environment variable names a gated command
  must not be called with (the generic ``env`` and ``export`` forms are always checked).
* ``command_state_markers``: substrings that mark the gated command's own failure record
  or lock; only the owner may change them.
* ``order_keys``: order spec keys a step must carry before a gated command may run.

With nothing configured nothing is protected by name: no path, keychain item or command is
named, so those checks never fire. The rules that need no name stay on: keychain dumps,
unnamed generic-password lookups, Linux keyring lookups and a pin reveal are denied.
A value that cannot be read (bad JSON, wrong type) counts as not configured.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache

ENV = "SCA_PAYMENT_GUARD"

DEFAULT_ORDER_KEYS = ("item", "price", "address", "card")

#: Settings key to field name; one place so the profile, the env and the guards agree.
_LIST_KEYS = (
    "protected_paths",
    "protected_keychain_services",
    "gated_commands",
    "env_override_names",
    "command_state_markers",
    "order_keys",
)


def _names(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(s.strip() for s in raw if isinstance(s, str) and s.strip()))


@dataclass(frozen=True)
class PaymentGuardConfig:
    protected_paths: tuple[str, ...] = ()
    protected_keychain_services: tuple[str, ...] = ()
    gated_commands: tuple[str, ...] = ()
    env_override_names: tuple[str, ...] = ()
    command_state_markers: tuple[str, ...] = ()
    order_keys: tuple[str, ...] = DEFAULT_ORDER_KEYS

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object] | None) -> PaymentGuardConfig:
        if not isinstance(raw, Mapping):
            return cls()
        values = {key: _names(raw.get(key)) for key in _LIST_KEYS}
        values["order_keys"] = values["order_keys"] or DEFAULT_ORDER_KEYS
        return cls(**values)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None) -> PaymentGuardConfig:
        text = ((env or {}).get(ENV) or "").strip()
        if not text:
            return cls()
        try:
            return cls.from_mapping(json.loads(text))
        except ValueError:
            return cls()

    def to_env_value(self) -> str:
        """JSON for ENV; "" when nothing is configured, so the variable is left out."""
        data = {key: list(getattr(self, key)) for key in _LIST_KEYS if key != "order_keys"}
        if self.order_keys != DEFAULT_ORDER_KEYS:
            data["order_keys"] = list(self.order_keys)
        if not any(data.values()):
            return ""
        return json.dumps(data, ensure_ascii=False, sort_keys=True)

    def as_dict(self) -> dict[str, list[str]]:
        return {key: list(getattr(self, key)) for key in _LIST_KEYS}


def _literals(names: tuple[str, ...]) -> str:
    return "|".join(re.escape(n) for n in names)


@lru_cache(maxsize=32)
def literal_pattern(names: tuple[str, ...]) -> re.Pattern[str] | None:
    """Case-insensitive search pattern for any of the names as literal text; None when empty."""
    return re.compile(_literals(names), re.IGNORECASE) if names else None


@lru_cache(maxsize=32)
def redirect_pattern(names: tuple[str, ...]) -> re.Pattern[str] | None:
    """A shell redirect (> or >>) whose target contains one of the names."""
    return re.compile(r">>?\s*\S*(?:" + _literals(names) + ")", re.IGNORECASE) if names else None


@lru_cache(maxsize=32)
def env_override_pattern(names: tuple[str, ...]) -> re.Pattern[str]:
    """A variable assignment from the configured names, or a bare env/export prefix."""
    assign = r"(?:" + "|".join(names) + r")\s*=|" if names else ""
    return re.compile(assign + r"(?<![\w-])(?:env|export)\s")


@lru_cache(maxsize=32)
def marker_pattern(names: tuple[str, ...]) -> re.Pattern[str] | None:
    return re.compile(_literals(names)) if names else None
