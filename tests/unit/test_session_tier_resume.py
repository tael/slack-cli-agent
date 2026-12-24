"""A turn of a different speaker tier must not resume an existing session.

claude ignores --append-system-prompt on --resume and replays the system prompt of the
turn that opened the session; codex likewise keeps the first turn's instructions in
context. So resuming an owner session from a lower tier would leak owner instructions.
"""

from __future__ import annotations

from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.session.manager import SessionManager
from slack_cli_agent.session.ports import SessionKey, SessionRecord
from slack_cli_agent.session.store import SqliteSessionStore

KEY = SessionKey(scope="thread", key="C1:1")


def _manager(store) -> SessionManager:
    ids = iter(f"new-{i}" for i in range(1, 10))
    return SessionManager(store, RuntimeSettings(), now=lambda: 1000.0,
                          new_session_id=lambda: next(ids))


class TestVerdict:
    def test_same_grade_inherits(self, database) -> None:
        mgr = _manager(SqliteSessionStore(database))
        first = mgr.resolve(KEY, engine="claude", tier="owner")
        again = mgr.resolve(KEY, engine="claude", tier="owner")
        assert again.resume is True
        assert again.session_id == first.session_id

    def test_opens_a_new_session_if_the_grade_changes(self, database) -> None:
        mgr = _manager(SqliteSessionStore(database))
        first = mgr.resolve(KEY, engine="claude", tier="owner")
        other = mgr.resolve(KEY, engine="claude", tier="delegated")
        assert other.resume is False
        assert other.rebuild_full is True
        assert other.session_id != first.session_id

    def test_new_session_records_grade_of_opened_turn(self, database) -> None:
        store = SqliteSessionStore(database)
        mgr = _manager(store)
        mgr.resolve(KEY, engine="claude", tier="owner")
        mgr.resolve(KEY, engine="claude", tier="delegated")
        record = store.get(KEY)
        assert record is not None and record.tier == "delegated"
        assert mgr.resolve(KEY, engine="claude", tier="owner").resume is False

    def test_an_old_record_without_a_grade_is_not_carried_over(self, database) -> None:
        store = SqliteSessionStore(database)
        store.put(SessionRecord(scope=KEY.scope, key=KEY.key, session_id="old", engine="claude",
                                created_at=999.0, last_seen_ts="", updated_at=999.0))
        decision = _manager(store).resolve(KEY, engine="claude", tier="read")
        assert decision.resume is False

    def test_reset_for_restart_also_records_grade(self, database) -> None:
        store = SqliteSessionStore(database)
        mgr = _manager(store)
        mgr.reset(KEY, engine="claude", tier="bot")
        assert mgr.resolve(KEY, engine="claude", tier="bot").resume is True


class TestPipeline:
    def test_non_owner_turn_does_not_take_over_owner_session(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response(), ok_response()])
        pipeline.handle(make_ctx(user="UOWNER", ts="1.1", thread_ts="1.1"))
        pipeline.handle(make_ctx(user="U1", ts="1.2", thread_ts="1.1"))
        first, second = parts["runner"].calls
        assert first.resume is False
        assert second.resume is False
        assert second.session_id != "sess-1"

    def test_same_speaker_grade_inherits_session(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response(), ok_response()])
        pipeline.handle(make_ctx(user="UOWNER", ts="1.1", thread_ts="1.1"))
        pipeline.handle(make_ctx(user="UOWNER", ts="1.2", thread_ts="1.1"))
        second = parts["runner"].calls[1]
        assert second.resume is True
        assert second.session_id == "sess-1"
