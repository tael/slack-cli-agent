"""Token usage value object shared by every engine."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

USAGE_FIELDS: tuple[str, ...] = (
    "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens",
)


def native_thinking_tokens(usage: Mapping[str, Any]) -> int | None:
    """output_tokens_details.thinking_tokens of a Claude usage dict; None when it is absent."""
    details = usage.get("output_tokens_details")
    value = details.get("thinking_tokens") if isinstance(details, Mapping) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(frozen=True)
class Usage:
    """Token usage for one engine turn.

    Field names are the common vocabulary; from_native() translates each
    engine's actual keys (e.g. cache_read_input_tokens) into them via a
    per-engine key_map.

    A missing native key is not a zero — it means this engine's output can't
    answer that field, not that it spent nothing. `unavailable` names which
    common fields that turn was for, and participates in equality like every
    other field: a turn whose usage is partly unreadable is not the same Usage
    as one that counted zero everywhere. Use equivalent_values() below when a
    caller only cares about the counted numbers, not which fields were readable.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0
    unavailable: frozenset[str] = field(default_factory=frozenset)
    #: Part of output_tokens, not an addition to it. None when the engine did not report it.
    thinking_tokens: int | None = None

    @classmethod
    def from_native(cls, data: Mapping[str, Any] | None, key_map: Mapping[str, str]) -> Usage:
        """Translates another engine's native usage dict via key_map.

        key_map maps a common field name (one of USAGE_FIELDS) to that
        engine's own key for it. A common field with no entry in key_map, or
        whose native key isn't present in data, is recorded in unavailable
        instead of being read as a zero.
        """
        if not isinstance(data, Mapping):
            return cls(unavailable=frozenset(USAGE_FIELDS))
        values: dict[str, int] = {}
        unavailable: set[str] = set()
        for field_name in USAGE_FIELDS:
            native_key = key_map.get(field_name)
            if native_key is None or native_key not in data:
                unavailable.add(field_name)
                values[field_name] = 0
                continue
            values[field_name] = int(data.get(native_key) or 0)
        return cls(
            **values, unavailable=frozenset(unavailable), thinking_tokens=native_thinking_tokens(data),
        )

    def as_audit_dict(self) -> dict[str, Any]:
        """JSON-safe form for the audit record. Lives here rather than at the
        call site because every engine goes through the same audit path, and a
        frozenset leaking into json.dumps raises and drops the whole request.
        """
        record: dict[str, Any] = {name: getattr(self, name) for name in USAGE_FIELDS}
        record["unavailable"] = sorted(self.unavailable)
        if self.thinking_tokens is not None:
            record["thinking_tokens"] = self.thinking_tokens
        return record


def equivalent_values(a: Usage, b: Usage) -> bool:
    """Compares only the four counted fields, ignoring which side could read them.

    For callers holding a usage dict that happens not to cover every field: they
    want the numbers it does have to line up, not both sides to agree on what is
    unavailable.
    """
    return tuple(getattr(a, name) for name in USAGE_FIELDS) == tuple(getattr(b, name) for name in USAGE_FIELDS)
