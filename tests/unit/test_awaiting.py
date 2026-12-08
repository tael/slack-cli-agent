"""Awaiting-reply state store (session/awaiting.py).

The state must survive restarts so a short approval arriving hours later is not dropped as chatter.
"""

from __future__ import annotations

import pytest

from slack_cli_agent.session.awaiting import AwaitingPort, SqliteAwaitingStore


@pytest.fixture
def clock() -> dict[str, float]:
    return {"값": 1000.0}


@pytest.fixture
def store(database, clock) -> SqliteAwaitingStore:
    return SqliteAwaitingStore(database, now=lambda: clock["값"])


class TestContract:
    def test_implementation_satisfies_port_contract(self, store: SqliteAwaitingStore) -> None:
        assert isinstance(store, AwaitingPort)


class TestDefaultBehavior:
    def test_not_standby_if_never_marked(self, store: SqliteAwaitingStore) -> None:
        assert store.is_awaiting("C1", "111.1") is False

    def test_marked_as_on_standby_it_is_read(self, store: SqliteAwaitingStore) -> None:
        store.set_awaiting("C1", "111.1", True)
        assert store.is_awaiting("C1", "111.1") is True

    def test_marking_false_means_not_standby(self, store: SqliteAwaitingStore) -> None:
        store.set_awaiting("C1", "111.1", True)
        store.set_awaiting("C1", "111.1", False)
        assert store.is_awaiting("C1", "111.1") is False

    def test_clearing_with_false_does_not_blow_up_when_never_marked(self, store: SqliteAwaitingStore) -> None:
        store.set_awaiting("C1", "999.9", False)
        assert store.is_awaiting("C1", "999.9") is False

    def test_marking_again_overwrites(self, store: SqliteAwaitingStore) -> None:
        store.set_awaiting("C1", "111.1", True)
        store.set_awaiting("C1", "111.1", True)
        assert store.is_awaiting("C1", "111.1") is True

    def test_different_channels_are_counted_separately(self, store: SqliteAwaitingStore) -> None:
        store.set_awaiting("C1", "111.1", True)
        assert store.is_awaiting("C2", "111.1") is False

    def test_different_thread_counts_separately(self, store: SqliteAwaitingStore) -> None:
        store.set_awaiting("C1", "111.1", True)
        assert store.is_awaiting("C1", "222.2") is False


class TestExpiry:
    def test_default_lifetime_is_24_hours(self, database) -> None:
        from slack_cli_agent.session.awaiting import DEFAULT_AWAITING_MAX_AGE_SEC

        assert DEFAULT_AWAITING_MAX_AGE_SEC == 24 * 3600

    def test_standby_within_lifetime(self, store: SqliteAwaitingStore, clock) -> None:
        store.set_awaiting("C1", "111.1", True)
        clock["값"] += 23 * 3600
        assert store.is_awaiting("C1", "111.1") is True

    def test_not_standby_after_lifetime_expires(self, database, clock) -> None:
        store = SqliteAwaitingStore(database, max_age_sec=100.0, now=lambda: clock["값"])
        store.set_awaiting("C1", "111.1", True)
        clock["값"] += 101.0
        assert store.is_awaiting("C1", "111.1") is False

    def test_marking_again_renews_the_lifetime(self, database, clock) -> None:
        store = SqliteAwaitingStore(database, max_age_sec=100.0, now=lambda: clock["값"])
        store.set_awaiting("C1", "111.1", True)
        clock["값"] += 90.0
        store.set_awaiting("C1", "111.1", True)
        clock["값"] += 90.0
        assert store.is_awaiting("C1", "111.1") is True
