from __future__ import annotations

from dataclasses import replace

from pipeline_support import swap
from test_pipeline import build_pipeline, make_ctx, ok_response

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.mcp_routing import (
    decode_servers,
    encode_servers,
    select_mcp_servers,
)
from slack_cli_agent.core.turn_decisions import turn_token_warning
from slack_cli_agent.engine.base import Usage
from slack_cli_agent.session.manager import THRESHOLD_RESET_REASON, SessionManager
from slack_cli_agent.session.ports import SessionKey
from slack_cli_agent.session.store import SqliteSessionStore

KEY = SessionKey(scope="thread", key="C1:1")

ROUTING = {
    "always": ["slack", "local-rag"],
    "groups": {
        "data": {"when": ["스노우플레이크", "re:\\bsql\\b"], "servers": ["snowflake", "metabase"]},
        "docs": {"when": ["노션", "notion"], "servers": ["notion"]},
    },
    "fallback": "all",
}


class TestRouting:
    def test_no_pick_without_config(self) -> None:
        assert select_mcp_servers(None, "노션 문서") is None
        assert select_mcp_servers({}, "노션 문서") is None
        assert select_mcp_servers({"groups": "틀린 형식"}, "노션 문서") is None

    def test_it_attaches_the_matching_bundle_and_the_always_on_bundle(self) -> None:
        assert select_mcp_servers(ROUTING, "노션 페이지 찾아줘") == frozenset(
            {"slack", "local-rag", "notion"}
        )

    def test_regex_and_case_insensitivity(self) -> None:
        assert select_mcp_servers(ROUTING, "이 SQL 돌려줘") == frozenset(
            {"slack", "local-rag", "snowflake", "metabase"}
        )
        assert select_mcp_servers(ROUTING, "Notion 링크") == frozenset(
            {"slack", "local-rag", "notion"}
        )

    def test_matching_multiple_bundles_are_merged(self) -> None:
        got = select_mcp_servers(ROUTING, "스노우플레이크 결과를 노션에 정리")
        assert got == frozenset({"slack", "local-rag", "snowflake", "metabase", "notion"})

    def test_all_if_classification_is_uncertain(self) -> None:
        assert select_mcp_servers(ROUTING, "안녕하세요") is None

    def test_fallback_always_is_standing_bundle_only(self) -> None:
        routing = {**ROUTING, "fallback": "always"}
        assert select_mcp_servers(routing, "안녕하세요") == frozenset({"slack", "local-rag"})

    def test_resumption_turn_keeps_server_attached_earlier(self) -> None:
        got = select_mcp_servers(ROUTING, "노션 페이지", previous="snowflake,slack")
        assert got == frozenset({"slack", "local-rag", "notion", "snowflake"})

    def test_if_all_attached_earlier_all_again_this_time(self) -> None:
        assert select_mcp_servers(ROUTING, "노션 페이지", previous="*") is None

    def test_ignores_invalid_regex(self) -> None:
        routing = {"groups": {"x": {"when": ["re:(", "노션"], "servers": ["notion"]}}}
        assert select_mcp_servers(routing, "노션") == frozenset({"notion"})

    def test_encoding_round_trip(self) -> None:
        assert encode_servers(None) == "*"
        assert decode_servers(encode_servers(None)) is None
        assert decode_servers(encode_servers(frozenset({"b", "a"}))) == frozenset({"a", "b"})
        assert decode_servers("") == frozenset()


def _manager(store, limit: int = 150000) -> SessionManager:
    ids = iter(f"new-{i}" for i in range(1, 20))
    return SessionManager(store, RuntimeSettings(context_reset_tokens=limit),
                          now=lambda: 1000.0, new_session_id=lambda: next(ids))


class TestSessionRecordAndThreshold:
    def test_turn_record_is_stored_and_carried_in_resumption_verdict(self, database) -> None:
        store = SqliteSessionStore(database)
        mgr = _manager(store)
        first = mgr.resolve(KEY, engine="claude", tier="owner")
        mgr.record_turn(KEY, first.session_id, mcp_servers="notion,slack", context_tokens=90000)
        record = store.get(KEY)
        assert record is not None
        assert record.mcp_servers == "notion,slack"
        assert record.last_context_tokens == 90000
        again = mgr.resolve(KEY, engine="claude", tier="owner")
        assert again.resume is True
        assert again.mcp_servers == "notion,slack"
        assert again.reset_reason == ""

    def test_does_not_touch_other_session_records(self, database) -> None:
        store = SqliteSessionStore(database)
        mgr = _manager(store)
        mgr.resolve(KEY, engine="claude", tier="owner")
        mgr.record_turn(KEY, "other", mcp_servers="x", context_tokens=1)
        record = store.get(KEY)
        assert record is not None and record.mcp_servers == "" and record.last_context_tokens == 0

    def test_new_session_at_or_above_threshold(self, database) -> None:
        store = SqliteSessionStore(database)
        mgr = _manager(store)
        first = mgr.resolve(KEY, engine="claude", tier="owner")
        mgr.record_turn(KEY, first.session_id, mcp_servers="notion", context_tokens=150000)
        nxt = mgr.resolve(KEY, engine="claude", tier="owner")
        assert nxt.resume is False and nxt.rebuild_full is True
        assert nxt.session_id != first.session_id
        assert nxt.reset_reason == THRESHOLD_RESET_REASON
        assert nxt.previous_context_tokens == 150000
        assert nxt.mcp_servers == ""
        record = store.get(KEY)
        assert record is not None and record.last_context_tokens == 0

    def test_takes_over_below_threshold(self, database) -> None:
        store = SqliteSessionStore(database)
        mgr = _manager(store)
        first = mgr.resolve(KEY, engine="claude", tier="owner")
        mgr.record_turn(KEY, first.session_id, mcp_servers="", context_tokens=149999)
        assert mgr.resolve(KEY, engine="claude", tier="owner").resume is True

    def test_0_turns_it_off(self, database) -> None:
        store = SqliteSessionStore(database)
        mgr = _manager(store, limit=0)
        first = mgr.resolve(KEY, engine="claude", tier="owner")
        mgr.record_turn(KEY, first.session_id, mcp_servers="", context_tokens=10**7)
        assert mgr.resolve(KEY, engine="claude", tier="owner").resume is True

    def test_resumes_if_new_session_cannot_be_opened(self, database) -> None:
        store = SqliteSessionStore(database)
        calls = iter(["s-1"])

        def ids() -> str:
            return next(calls)

        mgr = SessionManager(store, RuntimeSettings(context_reset_tokens=10),
                             now=lambda: 1000.0, new_session_id=ids)
        first = mgr.resolve(KEY, engine="claude", tier="owner")
        mgr.record_turn(KEY, first.session_id, mcp_servers="", context_tokens=100)
        again = mgr.resolve(KEY, engine="claude", tier="owner")
        assert again.resume is True and again.session_id == "s-1"


def _big(session_id: str = "sess-1"):
    return replace(
        ok_response(session_id=session_id),
        turns=2,
        usage=Usage(input_tokens=4, output_tokens=10,
                    cache_creation_tokens=100000, cache_read_tokens=200000),
    )


class TestPipeline:
    def test_the_routing_selection_is_carried_on_the_request_and_kept_in_the_session(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response(), ok_response()])
        swap(pipeline, mcp_routing=ROUTING)
        pipeline.handle(make_ctx(user="UOWNER", ts="1.1", thread_ts="1.1", text="노션 찾아줘"))
        pipeline.handle(make_ctx(user="UOWNER", ts="1.2", thread_ts="1.1", text="SQL 돌려줘"))
        first, second = parts["runner"].calls
        assert first.mcp_selection == frozenset({"slack", "local-rag", "notion"})
        assert second.resume is True
        assert second.mcp_selection == frozenset(
            {"slack", "local-rag", "notion", "snowflake", "metabase"}
        )

    def test_without_routing_nothing_is_selected(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response()])
        pipeline.handle(make_ctx(user="UOWNER", ts="1.1", thread_ts="1.1", text="노션"))
        assert parts["runner"].calls[0].mcp_selection is None

    def test_large_context_makes_next_request_a_new_session(self) -> None:
        ids = iter(f"session-{i}" for i in range(1, 10))
        store_mgr = SessionManager(
            __import__("test_pipeline").InMemorySessionStore(),
            RuntimeSettings(context_reset_tokens=150000),
            now=lambda: 1000.0, new_session_id=lambda: next(ids),
        )
        pipeline, parts = build_pipeline(
            responses=[_big("session-1"), ok_response(session_id="session-2")],
            sessions=store_mgr,
        )
        pipeline.handle(make_ctx(user="UOWNER", ts="1.1", thread_ts="1.1"))
        pipeline.handle(make_ctx(user="UOWNER", ts="1.2", thread_ts="1.1"))
        first, second = parts["runner"].calls
        assert second.resume is False
        assert second.session_id != first.session_id
        assert "새 세션으로 이어 갑니다" in second.prompt
        record = parts["audit"].records[-1]
        assert record["context_reset"] is True
        assert record["context_reset_reason"] == "threshold"
        assert parts["audit"].records[0]["context_reset"] is False
        assert "context_reset_reason" not in parts["audit"].records[0]


class TestTurnTokenWarning:
    def test_writes_total_and_call_count_when_over_threshold(self) -> None:
        warning = turn_token_warning(_big(), 300000)
        assert "300014" in warning
        assert "엔진 호출 2회" in warning

    def test_does_not_warn_below_threshold(self) -> None:
        assert turn_token_warning(_big(), 400000) == ""

    def test_0_or_below_turns_it_off(self) -> None:
        assert turn_token_warning(_big(), 0) == ""
        assert turn_token_warning(_big(), -1) == ""

    def test_without_usage_it_does_not_warn(self) -> None:
        assert turn_token_warning(replace(_big(), usage=None), 1) == ""

    def test_pipeline_leaves_warning_at_turn_end(self, caplog) -> None:
        pipeline, _ = build_pipeline(responses=[_big("session-1")])
        pipeline._turn_token_warn = 300000
        with caplog.at_level("WARNING"):
            pipeline.handle(make_ctx(user="UOWNER", ts="1.1", thread_ts="1.1"))
        assert any("턴 토큰 300014" in r.getMessage() for r in caplog.records)

    def test_there_is_no_log_while_off(self) -> None:
        pipeline, _ = build_pipeline(responses=[_big("session-1")])
        assert pipeline._turn_token_warn == 0
