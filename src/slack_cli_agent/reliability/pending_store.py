"""Channels whose catch-up could not confirm history, and since when.

Kept in state.db so a restart neither resets the alert clock nor drops a
channel that is still unchecked. The table is created here with IF NOT EXISTS
rather than as a numbered migration, like the welcome store.
"""

from __future__ import annotations

from typing import Protocol

from ..storage.database import Database
from ..storage.repository import SqliteRepository

_TABLE = (
    "CREATE TABLE IF NOT EXISTS catchup_pending ("
    " channel TEXT PRIMARY KEY, first_failure REAL NOT NULL, tries INTEGER NOT NULL)"
)


class PendingChannelStore(Protocol):
    def load(self) -> dict[str, tuple[float, int]]: ...

    def save(self, channel: str, first_failure: float, tries: int) -> None: ...

    def remove(self, channel: str) -> None: ...

    def clear(self) -> None: ...


class MemoryPendingChannelStore:
    """Keeps nothing across processes."""

    def load(self) -> dict[str, tuple[float, int]]:
        return {}

    def save(self, channel: str, first_failure: float, tries: int) -> None:
        pass

    def remove(self, channel: str) -> None:
        pass

    def clear(self) -> None:
        pass


class SqlitePendingChannelStore(SqliteRepository):
    def __init__(self, db: Database) -> None:
        super().__init__(db)
        self._execute(_TABLE)

    def load(self) -> dict[str, tuple[float, int]]:
        rows = self._fetch_all("SELECT channel, first_failure, tries FROM catchup_pending")
        return {str(r["channel"]): (float(r["first_failure"]), int(r["tries"])) for r in rows}

    def save(self, channel: str, first_failure: float, tries: int) -> None:
        self._execute(
            "INSERT INTO catchup_pending (channel, first_failure, tries) VALUES (?, ?, ?) "
            "ON CONFLICT(channel) DO UPDATE SET first_failure = excluded.first_failure, tries = excluded.tries",
            (channel, first_failure, tries),
        )

    def remove(self, channel: str) -> None:
        self._execute("DELETE FROM catchup_pending WHERE channel = ?", (channel,))

    def clear(self) -> None:
        self._execute("DELETE FROM catchup_pending")
