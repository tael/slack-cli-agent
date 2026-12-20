"""The Stop hook's own verdict on one Stop, handed to the interactive turn driver.

The finish hook runs beside the recording shim, so the shim cannot tell whether
a Stop was blocked. The hook writes one StopOutcome file per Stop into the turn
directory named by STOP_OUTCOME_ENV; the driver pairs them with the recorded
Stops and, when the latest one was allowed, skips its wait for a late block.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from pathlib import Path

from slack_cli_agent.storage.atomic_file import write_text_atomic

STOP_OUTCOME_ENV = "SCA_STOP_OUTCOME_DIR"
STOP_OUTCOME_EVENT = "StopOutcome"
OUTCOME_ALLOW = "allow"
OUTCOME_BLOCK = "block"
#: The hook ended without judging the answer because the turn is not finished
#: (teammates still working); the driver must not treat it as the final allow.
OUTCOME_DEFER = "defer"


def record_outcome(
    payload: Mapping[str, object],
    outcome: str,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Writes the verdict for this Stop; None when no turn directory is named or the write fails."""
    turn_dir = (os.environ if env is None else env).get(STOP_OUTCOME_ENV)
    if not turn_dir:
        return None
    body: dict[str, object] = {
        "hook_event_name": STOP_OUTCOME_EVENT,
        "outcome": outcome,
        "stop_hook_active": bool(payload.get("stop_hook_active")),
    }
    for key in ("prompt_id", "session_id", "last_assistant_message"):
        if isinstance(payload.get(key), str):
            body[key] = payload[key]
    path = Path(turn_dir) / f"{STOP_OUTCOME_EVENT}-{time.monotonic_ns()}.json"
    try:
        write_text_atomic(path, json.dumps(body, ensure_ascii=False))
    except OSError:
        return None
    return path
