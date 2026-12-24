"""Who is present in a thread, read once per turn beside the turn's own setup."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future

from .context import RequestContext

# Same name as the pipeline module so log lines keep their %(name)s.
log = logging.getLogger("slack_cli_agent.core.pipeline")

# The thread read for who is present starts with the turn and is shared by the two composes of its prompt (the early
# engine start, then the user prompt). A later turn on the same message (auto resume) reads again.
_PEOPLE_MEMO_SEC = 10.0

_People = tuple[tuple[str, str], ...]
_PeopleKey = tuple[str, str, str]


class _PeopleMemo:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[_PeopleKey, tuple[float, Future[_People]]] = {}

    def future(self, key: _PeopleKey, now: float, read: Callable[[], _People]) -> Future[_People]:
        with self._lock:
            self._items = {k: v for k, v in self._items.items() if now - v[0] < _PEOPLE_MEMO_SEC}
            if (hit := self._items.get(key)) is not None:
                return hit[1]
            future: Future[_People] = Future()
            self._items[key] = (now, future)
        threading.Thread(target=self._read, args=(future, read), name="people-read", daemon=True).start()
        return future

    @staticmethod
    def _read(future: Future[_People], read: Callable[[], _People]) -> None:
        try:
            future.set_result(read())
        except BaseException as exc:  # noqa: BLE001 - handed to the waiting caller
            future.set_exception(exc)

    def forget(self, key: _PeopleKey, future: Future[_People]) -> None:
        with self._lock:
            if (hit := self._items.get(key)) is not None and hit[1] is future:
                del self._items[key]


class PresentPeople:
    def __init__(
        self, participants: Callable[[str, str], _People] | None, monotonic: Callable[[], float],
    ) -> None:
        self._participants = participants
        self._monotonic = monotonic
        self._memo = _PeopleMemo()

    def prefetch(self, ctx: RequestContext) -> None:
        """Starts the thread read the prompt will ask for, so its Slack call runs beside the turn's own setup."""
        if self._participants is not None:
            self._future(ctx, self._participants)

    def _future(self, ctx: RequestContext, read: Callable[[str, str], _People]) -> Future[_People]:
        return self._memo.future(_key(ctx), self._monotonic(), lambda: read(ctx.channel, ctx.thread_ts))

    def present(self, ctx: RequestContext) -> _People:
        # A lookup failure just omits this from the prompt; it must not block the reply.
        if self._participants is None:
            return ()
        future = self._future(ctx, self._participants)
        try:
            return future.result()
        except Exception as exc:  # noqa: BLE001 — a lookup failure must not block the reply, just omit this from the prompt
            self._memo.forget(_key(ctx), future)
            log.warning("함께 있는 사람을 세지 못했다 : %s", exc)
            return ()


def _key(ctx: RequestContext) -> _PeopleKey:
    return ctx.channel, ctx.thread_ts, ctx.ts
