"""Per-request claim files that decide which side posts a request's first ack.

The ingress process and the worker are different processes, so the choice is
made on the file system: whoever creates the request's file with O_EXCL posts,
the other side posts nothing and reads the winner's record instead.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ..storage.atomic_file import write_text_atomic

log = logging.getLogger(__name__)

HAIKU_OWNER = "haiku"
WORKER_OWNER = "worker"
#: Taken by the worker when it ends without an ack, so a late ack cannot land after the answer.
CLOSED_OWNER = "closed"

STATE_CLAIMED = "claimed"
STATE_POSTED = "posted"
STATE_FAILED = "failed"
STATE_CLOSED = "closed"

_UNSAFE_RE = re.compile(r"[^0-9A-Za-z._-]")


def _file_name(channel: str, ts: str) -> str:
    return f"{_UNSAFE_RE.sub('_', channel)}-{_UNSAFE_RE.sub('_', ts)}.json"


class RequestClaim:
    """The claim file of one request."""

    def __init__(self, path: Path, *, now: Callable[[], float] = time.time) -> None:
        self._path = path
        self._now = now

    def claim(self, owner: str) -> bool:
        """True when this call created the file, so the caller may post."""
        state = STATE_CLOSED if owner == CLOSED_OWNER else STATE_CLAIMED
        body = json.dumps({"state": state, "owner": owner, "at": self._now()}, ensure_ascii=False)
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        return True

    def read(self) -> dict[str, Any]:
        """The record, or `{}` while the file is absent, empty or half written."""
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def record_posted(self, *, owner: str, source: str, posted_at: float, message_ts: Sequence[str]) -> None:
        self._write({
            "state": STATE_POSTED, "owner": owner, "source": source,
            "posted_at": posted_at, "message_ts": list(message_ts),
        })

    def record_failed(self, *, owner: str, reason: str) -> None:
        self._write({"state": STATE_FAILED, "owner": owner, "reason": reason})

    def _write(self, record: dict[str, Any]) -> None:
        try:
            write_text_atomic(self._path, json.dumps(record, ensure_ascii=False), mode=0o666, parents=False)
        except OSError:
            log.warning("ack 선점 기록 실패: %s", self._path.name, exc_info=True)

    def wait_posted(
        self, timeout: float, *, poll_sec: float = 0.05, sleep: Callable[[float], None] = time.sleep,
    ) -> dict[str, Any] | None:
        """The posted record, waiting up to `timeout` for the claimant to write it.

        None when the claimant ended without posting, or the wait ran out.
        """
        waited = 0.0
        while True:
            record = self.read()
            if record.get("state") == STATE_POSTED:
                return record
            if record.get("state") in (STATE_FAILED, STATE_CLOSED) or waited >= timeout:
                return None
            sleep(poll_sec)
            waited += poll_sec


class AckClaims:
    """The claim directory, shared by the ingress and worker processes."""

    def __init__(
        self, directory: Path, *, now: Callable[[], float] = time.time,
        max_age_sec: float = 86400.0, prune_every_sec: float = 600.0,
    ) -> None:
        self._dir = directory
        self._now = now
        self._max_age = max_age_sec
        self._prune_every = prune_every_sec
        self._pruned_at = 0.0
        self._lock = threading.Lock()

    def for_request(self, channel: str, ts: str) -> RequestClaim:
        return RequestClaim(self._dir / _file_name(channel, ts), now=self._now)

    def prune(self) -> int:
        """Removes claim files older than the retention; at most once per interval."""
        with self._lock:
            now = self._now()
            if now - self._pruned_at < self._prune_every:
                return 0
            self._pruned_at = now
        removed = 0
        try:
            entries = list(self._dir.glob("*.json"))
        except OSError:
            return 0
        for path in entries:
            with contextlib.suppress(OSError):
                if now - path.stat().st_mtime > self._max_age:
                    path.unlink()
                    removed += 1
        return removed
