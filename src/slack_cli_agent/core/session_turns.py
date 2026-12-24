"""One turn at a time per session.

The queue serializes on thread_ts, but a DM message is its own thread_ts while
every message of that DM resumes one channel-scope session. Two engine
processes on one session mix the transcript, its delta and the usage. Other
sessions are not held up.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from ..config.channel import ChannelConfig
from ..session.ports import SessionKey, SessionScope
from .channel_kind import is_direct_message_channel
from .context import RequestContext
from .turn_contention import SESSION_TURN_LOCK, InflightTurns, timed_acquire


def scope_for(channel: str, config: ChannelConfig | None) -> str:
    """A DM has no threads, so it is always one channel-scope session."""
    if is_direct_message_channel(channel):
        return SessionScope.CHANNEL.value
    return config.session_scope if config else SessionScope.THREAD.value


def session_key(ctx: RequestContext, scope: str) -> SessionKey:
    value = ctx.channel if scope == SessionScope.CHANNEL else f"{ctx.channel}:{ctx.thread_ts}"
    return SessionKey(scope=scope, key=value)


class SessionTurnLocks:
    """Also the turn's contention scope: it opens when the turn asks for its session and closes when the turn ends."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._inflight = InflightTurns()
        # Dropped once nobody holds or waits for it, so the table does not grow
        # with every thread a bot ever served.
        self._locks: dict[tuple[str, str], tuple[threading.Lock, int]] = {}

    @contextmanager
    def turn(self, channel: str, thread_ts: str, config: ChannelConfig | None) -> Iterator[None]:
        scope = scope_for(channel, config)
        slot = (scope, channel if scope == SessionScope.CHANNEL else f"{channel}:{thread_ts}")
        with self._guard:
            lock, users = self._locks.get(slot) or (threading.Lock(), 0)
            self._locks[slot] = (lock, users + 1)
        try:
            with self._inflight.scope(), timed_acquire(SESSION_TURN_LOCK, lock):
                yield
        finally:
            with self._guard:
                lock, users = self._locks[slot]
                if users <= 1:
                    del self._locks[slot]
                else:
                    self._locks[slot] = (lock, users - 1)
