"""Append-only event log for observe-only channels."""

from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SEEN_LIMIT = 2048
"""Recent (channel, ts) pairs kept so the same post is not logged twice."""


def default_log_path(channel_id: str) -> Path:
    return Path.home() / ".shinji" / "agent-share" / "bus" / f"{channel_id}.jsonl"


class ObserveLog:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()

    def append(self, event: Mapping[str, Any], path: Path) -> None:
        """Writes one JSON line. Never raises: a failed write only warns."""
        channel = str(event.get("channel") or "")
        ts = str(event.get("ts") or "")
        try:
            with self._lock:
                key = (channel, ts)
                if ts and key in self._seen:
                    return
                row = {
                    "ts": ts,
                    "thread_ts": event.get("thread_ts") or ts,
                    "channel": channel,
                    "user": event.get("user") or "",
                    "bot_id": event.get("bot_id") or "",
                    "text": event.get("text") or "",
                    "received_at": datetime.now(UTC).isoformat(),
                }
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                self._seen[key] = None
                while len(self._seen) > SEEN_LIMIT:
                    self._seen.popitem(last=False)
        except (OSError, TypeError, ValueError) as exc:  # a log failure must not reach the event loop
            log.warning("이벤트 로그 쓰기 실패 : %s : %s", path, exc)
