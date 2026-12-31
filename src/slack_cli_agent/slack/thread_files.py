"""Files posted earlier in a thread, for a reply that carries none itself.

A file and the mention that asks about it often arrive as two messages, and
the event of the second one says nothing about the first.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

from .attachments import AttachmentStore
from .call_errors import SLACK_CALL_ERRORS
from .reply_pages import reply_pages

log = logging.getLogger(__name__)

_PAGE_SIZE = 200


class ThreadFiles:
    def __init__(
        self,
        client: Any,
        attachments: AttachmentStore,
        is_self: Callable[[Mapping[str, Any]], bool],
        max_pages: int,
        max_files: int = 5,
    ) -> None:
        self._client = client
        self._attachments = attachments
        self._is_self = is_self
        self._max_pages = max_pages
        self._max_files = max_files

    def before(self, channel: str, thread_ts: str, ts: str) -> tuple[dict[str, Any], ...]:
        """The newest files others posted in the thread before `ts`, oldest first.

        A failed read or download leaves the file out; the turn goes on without it.
        """
        if not thread_ts or thread_ts == ts:
            return ()
        try:
            query = {"channel": channel, "ts": thread_ts, "limit": _PAGE_SIZE}
            seen = {
                str(m.get("ts")): m
                for page in reply_pages(self._client, query, self._max_pages)
                for m in page
                if m.get("files") and m.get("ts") and float(m["ts"]) < float(ts) and not self._is_self(m)
            }
        except SLACK_CALL_ERRORS as exc:
            log.warning("스레드 첨부 조회 실패 : channel=%s error=%s", channel, exc)
            return ()
        newest_first: list[dict[str, Any]] = []
        for key in sorted(seen, key=float, reverse=True):
            room = self._max_files - len(newest_first)
            if room <= 0:
                break
            newest_first += reversed(self._attachments.earlier_files(seen[key])[:room])
        return tuple(reversed(newest_first))
