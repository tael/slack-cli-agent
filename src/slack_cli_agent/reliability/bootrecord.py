"""What a process recorded about itself at start.

The supervisor compares it with the checkout it restarted for, so "restarted"
can also say which commit the new process loaded.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class BootRecord:
    pid: int
    started_at: float
    #: Empty when the commit could not be determined.
    head: str = ""
    dirty: bool = False


def write_boot_record(path: Path, record: BootRecord) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(path.name + ".tmp")
    staging.write_text(
        json.dumps(
            {
                "pid": record.pid,
                "started_at": record.started_at,
                "head": record.head,
                "dirty": record.dirty,
            }
        ),
        encoding="utf-8",
    )
    staging.replace(path)


def read_boot_record(path: Path) -> BootRecord | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return BootRecord(
            pid=int(data["pid"]),
            started_at=float(data["started_at"]),
            head=str(data.get("head", "")),
            dirty=bool(data.get("dirty", False)),
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def remove_boot_record(path: Path, pid: int) -> None:
    """Removes the file only while it still holds `pid`: a newer process may
    already have replaced it."""
    record = read_boot_record(path)
    if record is not None and record.pid == pid:
        path.unlink(missing_ok=True)

