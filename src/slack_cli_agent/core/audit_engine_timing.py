"""The request audit row's stamps of when the engine started, got its prompt and first answered."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: Key of the block the runner stamps on a response's raw: wall-clock stamps of the engine run.
ENGINE_TIMING_RAW_KEY = "engine_timing"

#: Pairs of (stamp, derived item): seconds from the prompt reaching the engine to that stamp.
_DERIVED = (("first_output_at", "prompt_to_first_output_sec"), ("first_assistant_at", "prompt_to_first_assistant_sec"))


def engine_timing_audit_fields(raw: Mapping[str, Any]) -> dict[str, Any]:
    """`engine_timing` from the block the runner stamped; empty when the run recorded none (no stream-json run).

    A stamp the run never reached is absent, so a missing first_output_at means the engine gave no output.
    """
    block = raw.get(ENGINE_TIMING_RAW_KEY)
    if not isinstance(block, Mapping) or not block:
        return {}
    stamps = {name: value for name, value in block.items() if isinstance(value, (int, float))}
    sent = stamps.get("prompt_sent_at")
    if sent is not None:
        for stamp, derived in _DERIVED:
            if stamp in stamps:
                stamps[derived] = round(stamps[stamp] - sent, 3)
    return {"engine_timing": stamps}
