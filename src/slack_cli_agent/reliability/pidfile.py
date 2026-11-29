"""Records a running process's PID in the state directory.

An ingress and a worker process run separately, so a shared `bot.pid` would
have the two clobber each other; each writes its own `<role>.pid` instead.

The file is removed on a clean exit, but only if it still holds our own PID:
if a newer process has already claimed the slot, deleting the file would erase
the live process's record.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType

from .bootrecord import BootRecord, remove_boot_record, write_boot_record


class PidFile:
    """Context manager that owns a PID file for the current process."""

    def __init__(
        self,
        path: Path,
        *,
        boot_record: Path | None = None,
        head: Callable[[], tuple[str, bool]] | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._path = path
        self._pid = os.getpid()
        self._boot = boot_record
        self._head = head
        self._now = now

    def __enter__(self) -> PidFile:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Content stays a bare PID: supervisor.read_pid compares the whole file.
        self._path.write_text(f"{self._pid}\n")
        if self._boot is not None:
            head, dirty = "", False
            if self._head is not None:
                try:
                    head, dirty = self._head()
                except Exception:  # noqa: BLE001 -- recording must never block startup
                    head, dirty = "", False
            write_boot_record(
                self._boot,
                BootRecord(pid=self._pid, started_at=self._now(), head=head, dirty=dirty),
            )
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._boot is not None:
            remove_boot_record(self._boot, self._pid)
        try:
            current = self._path.read_text().strip()
        except FileNotFoundError:
            return
        if current == str(self._pid):
            self._path.unlink(missing_ok=True)
