"""Hook command that records each hook payload of one interactive turn.

Registered for Stop, SubagentStop, TeammateIdle, UserPromptSubmit, StopFailure
and SessionEnd. It only writes a file, always exits 0 and prints nothing, so it
can neither block nor alter the turn. The turn driver reads the files through
`completion.load_events`.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TextIO

RECORDED_EVENTS = (
    "Stop", "SubagentStop", "TeammateIdle", "UserPromptSubmit", "StopFailure", "SessionEnd",
)
UNKNOWN_EVENT = "Unknown"


def event_name(payload: Mapping[str, Any]) -> str:
    name = payload.get("hook_event_name")
    if isinstance(name, str) and name.isalnum():
        return name
    return UNKNOWN_EVENT


def write_exclusive(turn_dir: Path, name: str, stamp_ns: int, text: str) -> Path:
    """Creates <name>-<stamp>.json with O_EXCL so two hook processes never share a file.

    The content is staged and hard-linked into place: link fails on an existing
    name, so a reader sees no file or the whole file, and a collision bumps the stamp."""
    turn_dir.mkdir(parents=True, exist_ok=True)
    staging = turn_dir / f".{name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        while True:
            path = turn_dir / f"{name}-{stamp_ns}.json"
            try:
                os.link(staging, path)
            except FileExistsError:
                stamp_ns += 1
                continue
            return path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(staging)


def record(turn_dir: Path, raw: str, *, stamp_ns: int | None = None) -> Path | None:
    """Writes one hook payload; None when the input is not a JSON object."""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    stamp = time.monotonic_ns() if stamp_ns is None else stamp_ns
    return write_exclusive(turn_dir, event_name(payload), stamp, json.dumps(payload, ensure_ascii=False))


def main(argv: list[str], stdin: TextIO | None = None) -> int:
    try:
        if len(argv) == 2:
            record(Path(argv[1]), (stdin or sys.stdin).read())
    except Exception:  # noqa: BLE001
        print("stop_shim: record failed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
