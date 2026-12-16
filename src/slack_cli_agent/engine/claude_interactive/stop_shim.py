"""Hook command that records each hook payload of one interactive turn.

Registered for Stop, SubagentStop, TeammateIdle, UserPromptSubmit, StopFailure
and SessionEnd. It only writes a file, always exits 0 and prints nothing, so it
can neither block nor alter the turn. The turn driver reads the files through
`completion.load_events`.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TextIO

from slack_cli_agent.storage.atomic_file import write_text_atomic

RECORDED_EVENTS = (
    "Stop", "SubagentStop", "TeammateIdle", "UserPromptSubmit", "StopFailure", "SessionEnd",
)
UNKNOWN_EVENT = "Unknown"


def event_name(payload: Mapping[str, Any]) -> str:
    name = payload.get("hook_event_name")
    if isinstance(name, str) and name.isalnum():
        return name
    return UNKNOWN_EVENT


def record_path(turn_dir: Path, name: str, stamp_ns: int) -> Path:
    path = turn_dir / f"{name}-{stamp_ns}.json"
    while path.exists():
        stamp_ns += 1
        path = turn_dir / f"{name}-{stamp_ns}.json"
    return path


def record(turn_dir: Path, raw: str, *, stamp_ns: int | None = None) -> Path | None:
    """Writes one hook payload; None when the input is not a JSON object."""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    stamp = time.monotonic_ns() if stamp_ns is None else stamp_ns
    path = record_path(turn_dir, event_name(payload), stamp)
    write_text_atomic(path, json.dumps(payload, ensure_ascii=False))
    return path


def main(argv: list[str], stdin: TextIO | None = None) -> int:
    try:
        if len(argv) == 2:
            record(Path(argv[1]), (stdin or sys.stdin).read())
    except Exception:  # noqa: BLE001
        print("stop_shim: record failed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
