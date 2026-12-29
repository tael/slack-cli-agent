"""Channels whose catch-up could not confirm history, and since when, plus when each was last checked.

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
    " channel TEXT PRIMARY KEY, first_failure REAL NOT NULL, tries INTEGER NOT NULL,"
    " last_check REAL NOT NULL DEFAULT 0, since REAL NOT NULL DEFAULT 0)"
)


class PendingChannelStore(Protocol):
    def load(self) -> dict[str, tuple[float, int, float, float]]: ...

    def save(self, channel: str, first_failure: float, tries: int, last_check: float, since: float = 0.0) -> None: ...

    def remove(self, channel: str) -> None: ...

    def clear(self) -> None: ...


class MemoryPendingChannelStore:
    """Keeps nothing across processes."""

    def load(self) -> dict[str, tuple[float, int, float, float]]:
        return {}

    def save(self, channel: str, first_failure: float, tries: int, last_check: float, since: float = 0.0) -> None:
        pass

    def remove(self, channel: str) -> None:
        pass

    def clear(self) -> None:
        pass


class SqlitePendingChannelStore(SqliteRepository):
    def __init__(self, db: Database) -> None:
        super().__init__(db)
        self._execute(_TABLE)
        columns = {str(r["name"]) for r in self._fetch_all("PRAGMA table_info(catchup_pending)")}
        if "last_check" not in columns:
            self._execute("ALTER TABLE catchup_pending ADD COLUMN last_check REAL NOT NULL DEFAULT 0")
        if "since" not in columns:
            self._execute("ALTER TABLE catchup_pending ADD COLUMN since REAL NOT NULL DEFAULT 0")

    def load(self) -> dict[str, tuple[float, int, float, float]]:
        rows = self._fetch_all("SELECT channel, first_failure, tries, last_check, since FROM catchup_pending")
        return {
            str(r["channel"]): (float(r["first_failure"]), int(r["tries"]), float(r["last_check"]), float(r["since"]))
            for r in rows
        }

    def save(self, channel: str, first_failure: float, tries: int, last_check: float, since: float = 0.0) -> None:
        self._execute(
            "INSERT INTO catchup_pending (channel, first_failure, tries, last_check, since) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(channel) DO UPDATE SET first_failure = excluded.first_failure, "
            "tries = excluded.tries, last_check = excluded.last_check, since = excluded.since",
            (channel, first_failure, tries, last_check, since),
        )

    def remove(self, channel: str) -> None:
        self._execute("DELETE FROM catchup_pending WHERE channel = ?", (channel,))

    def clear(self) -> None:
        self._execute("DELETE FROM catchup_pending")
