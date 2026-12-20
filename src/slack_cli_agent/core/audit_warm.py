"""The request audit row's record of whether the engine start took over an early process."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: Key of the block the runner stamps on a response's raw: {"hit": bool, "miss": str}.
WARM_RAW_KEY = "warm"


def warm_audit_fields(raw: Mapping[str, Any]) -> dict[str, Any]:
    """`warm_hit` (+ `warm_miss_reason` on a miss) from the block the runner stamped on the response.

    Empty when the response did not pass through the runner (nothing to count),
    so a hit rate is hits over rows that carry the key.
    """
    block = raw.get(WARM_RAW_KEY)
    if not isinstance(block, Mapping) or not isinstance(block.get("hit"), bool):
        return {}
    if block["hit"]:
        return {"warm_hit": True}
    miss = block.get("miss")
    return {"warm_hit": False, "warm_miss_reason": miss if isinstance(miss, str) and miss else "unknown"}
