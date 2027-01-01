from __future__ import annotations

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.session.manager import SessionManager
from slack_cli_agent.session.ports import SessionKey, SessionRecord, SessionScope, SessionStore
from slack_cli_agent.session.store import SqliteSessionStore


def stored(store: SessionStore, session_key: SessionKey) -> SessionRecord:
    record = store.get(session_key)
    assert record is not None
    return record


def key(scope: str = SessionScope.THREAD, k: str = "T1") -> SessionKey:
    return SessionKey(scope=scope, key=k)


@pytest.fixture
def store(database) -> SqliteSessionStore:
    return SqliteSessionStore(database)


class TestSqliteSessionStoreContract:
    def test_implementation_satisfies_repository_contract(self, store: SqliteSessionStore) -> None:
        assert isinstance(store, SessionStore)


class TestSqliteSessionStoreGetPut:
    def test_missing_key_is_none(self, store: SqliteSessionStore) -> None:
        assert store.get(key()) is None

    def test_the_saved_record_is_restored_unchanged(self, store: SqliteSessionStore) -> None:
        record = SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="sid-1", engine="claude",
            created_at=100.0, last_seen_ts="", updated_at=100.0,
        )
        store.put(record)
        assert store.get(key()) == record

    def test_putting_again_to_same_key_overwrites(self, store: SqliteSessionStore) -> None:
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="sid-1", engine="claude",
            created_at=100.0, last_seen_ts="", updated_at=100.0,
        ))
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="sid-2", engine="codex",
            created_at=100.0, last_seen_ts="", updated_at=200.0,
        ))
        got = store.get(key())
        assert got is not None
        assert got.session_id == "sid-2"
        assert got.engine == "codex"

    def test_different_scope_is_separate_even_with_same_key(self, store: SqliteSessionStore) -> None:
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="C1", session_id="sid-thread", engine="claude",
            created_at=100.0, last_seen_ts="", updated_at=100.0,
        ))
        store.put(SessionRecord(
            scope=SessionScope.CHANNEL, key="C1", session_id="sid-channel", engine="claude",
            created_at=100.0, last_seen_ts="", updated_at=100.0,
        ))
        assert stored(store, key(SessionScope.THREAD, "C1")).session_id == "sid-thread"
        assert stored(store, key(SessionScope.CHANNEL, "C1")).session_id == "sid-channel"


class TestSqliteSessionStoreTouch:
    def test_touch_changes_only_the_last_seen_clock_time(self, store: SqliteSessionStore) -> None:
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="sid-1", engine="claude",
            created_at=100.0, last_seen_ts="", updated_at=100.0,
        ))
        store.touch(key(), "1700000000.000100")
        got = store.get(key())
        assert got is not None
        assert got.last_seen_ts == "1700000000.000100"
        assert got.updated_at == 100.0

    def test_touching_missing_key_raises_no_exception(self, store: SqliteSessionStore) -> None:
        store.touch(key(), "1.1")
        assert store.get(key()) is None


class TestSqliteSessionStoreExpire:
    def test_clears_only_records_before_baseline_time(self, store: SqliteSessionStore) -> None:
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="OLD", session_id="sid-old", engine="claude",
            created_at=100.0, last_seen_ts="", updated_at=100.0,
        ))
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="NEW", session_id="sid-new", engine="claude",
            created_at=900.0, last_seen_ts="", updated_at=900.0,
        ))
        removed = store.expire(before=500.0)
        assert removed == 1
        assert store.get(key(SessionScope.THREAD, "OLD")) is None
        assert store.get(key(SessionScope.THREAD, "NEW")) is not None


@pytest.fixture
def settings() -> RuntimeSettings:
    return RuntimeSettings(session_ttl_hours=24, channel_session_ttl_days=7)


@pytest.fixture
def manager(store: SqliteSessionStore, settings: RuntimeSettings) -> tuple[SessionManager, dict[str, float]]:
    clock = {"now": 1_000_000.0}
    ids = iter(["new-sid-1", "new-sid-2", "new-sid-3"])
    return SessionManager(
        store=store, settings=settings,
        now=lambda: clock["now"],
        new_session_id=lambda: next(ids),
    ), clock


class TestSessionManagerResolveNoRecord:
    def test_no_record_means_new_session_and_full_reconstruction_needed(self, manager) -> None:
        mgr, _clock = manager
        decision = mgr.resolve(key(), engine="claude")
        assert decision.resume is False
        assert decision.session_id == "new-sid-1"
        assert decision.rebuild_full is True
        assert decision.after_ts is None

    def test_a_new_record_remains_in_the_repository_after_a_verdict(self, manager, store: SqliteSessionStore) -> None:
        mgr, _clock = manager
        mgr.resolve(key(), engine="claude")
        got = store.get(key())
        assert got is not None
        assert got.session_id == "new-sid-1"
        assert got.engine == "claude"


class TestSessionManagerResolveExisting:
    def test_within_ttl_continues(self, manager, store: SqliteSessionStore) -> None:
        mgr, clock = manager
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="old-sid", engine="claude",
            created_at=clock["now"], last_seen_ts="1000.1", updated_at=clock["now"],
        ))
        clock["now"] += 3600
        decision = mgr.resolve(key(), engine="claude")
        assert decision.resume is True
        assert decision.session_id == "old-sid"
        assert decision.rebuild_full is False
        assert decision.after_ts == "1000.1"

    def test_past_ttl_is_new_session(self, manager, store: SqliteSessionStore) -> None:
        mgr, clock = manager
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="old-sid", engine="claude",
            created_at=clock["now"], last_seen_ts="1000.1", updated_at=clock["now"],
        ))
        clock["now"] += 25 * 3600
        decision = mgr.resolve(key(), engine="claude")
        assert decision.resume is False
        assert decision.rebuild_full is True
        assert decision.session_id == "new-sid-1"

    def test_channel_scope_is_7_day_ttl(self, manager, store: SqliteSessionStore) -> None:
        mgr, clock = manager
        ch_key = key(SessionScope.CHANNEL, "C1")
        store.put(SessionRecord(
            scope=SessionScope.CHANNEL, key="C1", session_id="old-sid", engine="claude",
            created_at=clock["now"], last_seen_ts="", updated_at=clock["now"],
        ))
        base = clock["now"]

        clock["now"] = base + 6 * 86400
        assert mgr.resolve(ch_key, engine="claude").resume is True

        store.put(SessionRecord(
            scope=SessionScope.CHANNEL, key="C1", session_id="old-sid", engine="claude",
            created_at=base, last_seen_ts="", updated_at=base,
        ))
        clock["now"] = base + 8 * 86400
        assert mgr.resolve(ch_key, engine="claude").resume is False

    def test_different_engine_does_not_resume(self, manager, store: SqliteSessionStore) -> None:
        mgr, clock = manager
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="old-sid", engine="codex",
            created_at=clock["now"], last_seen_ts="", updated_at=clock["now"],
        ))
        decision = mgr.resolve(key(), engine="claude")
        assert decision.resume is False
        assert decision.rebuild_full is True

    def test_a_legacy_named_row_resumes_when_the_caller_lists_that_name(
        self, manager, store: SqliteSessionStore,
    ) -> None:
        mgr, clock = manager
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="old-sid", engine="fallback",
            created_at=clock["now"], last_seen_ts="", updated_at=clock["now"],
        ))
        decision = mgr.resolve(key(), engine="claude", legacy_engines=("fallback",))
        assert decision.resume is True
        assert decision.session_id == "old-sid"
        assert stored(store, key()).engine == "claude"

    def test_a_legacy_named_row_is_a_mismatch_without_the_alias(
        self, manager, store: SqliteSessionStore,
    ) -> None:
        mgr, clock = manager
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="old-sid", engine="fallback",
            created_at=clock["now"], last_seen_ts="", updated_at=clock["now"],
        ))
        decision = mgr.resolve(key(), engine="codex")
        assert decision.resume is False
        assert decision.rebuild_full is True

    def test_continuing_pushes_ttl_to_now(self, manager, store: SqliteSessionStore) -> None:
        mgr, clock = manager
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="old-sid", engine="claude",
            created_at=clock["now"], last_seen_ts="", updated_at=clock["now"],
        ))
        clock["now"] += 3600
        mgr.resolve(key(), engine="claude")
        got = store.get(key())
        assert got is not None
        assert got.updated_at == clock["now"]


class TestSessionManagerUnfinishedSession:
    def test_names_the_session_until_a_turn_finishes_on_it(self, manager) -> None:
        mgr, _clock = manager
        assert mgr.unfinished_session(key()) == ""
        opened = mgr.resolve(key(), engine="claude")
        assert mgr.unfinished_session(key()) == opened.session_id
        mgr.touch(key(), "1000.1")
        assert mgr.unfinished_session(key()) == ""


class TestSessionManagerTouch:
    def test_touch_is_reflected_in_the_repository(self, manager, store: SqliteSessionStore) -> None:
        mgr, clock = manager
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="old-sid", engine="claude",
            created_at=clock["now"], last_seen_ts="", updated_at=clock["now"],
        ))
        mgr.touch(key(), "1234.5678")
        assert stored(store, key()).last_seen_ts == "1234.5678"


class TestSessionManagerReset:
    def test_reset_cuts_the_continuation_and_returns_a_new_session(self, manager, store: SqliteSessionStore) -> None:
        mgr, clock = manager
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="old-sid", engine="claude",
            created_at=clock["now"], last_seen_ts="1.1", updated_at=clock["now"],
        ))
        decision = mgr.reset(key(), engine="claude")
        assert decision.resume is False
        assert decision.rebuild_full is True
        assert decision.session_id == "new-sid-1"
        assert stored(store, key()).session_id == "new-sid-1"


class TestSessionManagerRetryPolicy:
    def test_failure_retries_with_new_conversation(self, manager) -> None:
        mgr, _clock = manager
        assert mgr.should_retry_with_new_session("nonzero_exit") is True
        assert mgr.should_retry_with_new_session("bad_json") is True

    def test_limit_exhaustion_is_not_retried(self, manager) -> None:
        mgr, _clock = manager
        assert mgr.should_retry_with_new_session("usage_limit") is False

    def test_an_unmet_assurance_is_not_retried_either(self, manager) -> None:
        """A new session does not change the engine's guarantee, so it would block again at
        the same point.
        """
        mgr, _clock = manager
        assert mgr.should_retry_with_new_session("capability_unmet") is False

    def test_engine_config_error_is_also_not_retried(self, manager) -> None:
        mgr, _clock = manager
        assert mgr.should_retry_with_new_session("engine_config") is False


class TestSqliteSessionStoreReassignSessionId:
    """The WHERE clause matches both session_id and engine so a concurrent session change is not overwritten."""

    def test_updates_and_returns_true_when_matching_expected(self, store: SqliteSessionStore) -> None:
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="tmp-sid", engine="codex",
            created_at=100.0, last_seen_ts="", updated_at=100.0,
        ))
        ok = store.reassign_session_id(
            key(), expected_session_id="tmp-sid", engine="codex",
            actual_session_id="real-sid", now=200.0,
        )
        assert ok is True
        got = store.get(key())
        assert got is not None
        assert got.session_id == "real-sid"
        assert got.updated_at == 200.0

    def test_returns_false_without_updating_when_unlike_expected(self, store: SqliteSessionStore) -> None:
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="changed-by-other", engine="codex",
            created_at=100.0, last_seen_ts="", updated_at=100.0,
        ))
        ok = store.reassign_session_id(
            key(), expected_session_id="tmp-sid", engine="codex",
            actual_session_id="real-sid", now=200.0,
        )
        assert ok is False
        got = store.get(key())
        assert got is not None
        assert got.session_id == "changed-by-other"

    def test_different_engine_does_not_update(self, store: SqliteSessionStore) -> None:
        store.put(SessionRecord(
            scope=SessionScope.THREAD, key="T1", session_id="tmp-sid", engine="claude",
            created_at=100.0, last_seen_ts="", updated_at=100.0,
        ))
        ok = store.reassign_session_id(
            key(), expected_session_id="tmp-sid", engine="codex",
            actual_session_id="real-sid", now=200.0,
        )
        assert ok is False
        assert stored(store, key()).session_id == "tmp-sid"

    def test_missing_key_returns_false(self, store: SqliteSessionStore) -> None:
        ok = store.reassign_session_id(
            key(), expected_session_id="tmp-sid", engine="codex",
            actual_session_id="real-sid", now=200.0,
        )
        assert ok is False


class TestSessionManagerReflectsActualSessionId:
    """Engines may return their own new session id instead of our temporary one. If it is not recorded, the next request
    tries to resume with an id the engine does not know and the conversation context is lost.
    """

    def test_replaced_with_actual_id(self, manager) -> None:
        mgr, _clock = manager
        key = SessionKey(scope="thread", key="T1")
        decision = mgr.resolve(key, engine="e")
        assert mgr.adopt_engine_session(key, decision.session_id, "e", "진짜") is True
        assert mgr.resolve(key, engine="e").session_id == "진짜"

    def test_does_nothing_if_empty_value(self, manager) -> None:
        mgr, _clock = manager
        key = SessionKey(scope="thread", key="T1")
        decision = mgr.resolve(key, engine="e")
        assert mgr.adopt_engine_session(key, decision.session_id, "e", "") is False
        assert mgr.resolve(key, engine="e").session_id == decision.session_id

    def test_same_value_does_nothing(self, manager) -> None:
        mgr, _clock = manager
        key = SessionKey(scope="thread", key="T1")
        decision = mgr.resolve(key, engine="e")
        assert mgr.adopt_engine_session(key, decision.session_id, "e", decision.session_id) is False
