"""DM session scope.

A DM has no threads; every message is a top-level message with its own ts, so
thread scope would open a new session per message. A DM must continue its
session in channel scope whether or not any scope is configured.
"""

from __future__ import annotations

from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.session.ports import SessionKey


def test_dm_session_continues_by_channel_scope_even_without_config() -> None:
    pipeline, parts = build_pipeline(responses=[ok_response(session_id="엔진발급")])
    ctx = make_ctx(channel="D1", user="U1", thread_ts="1700000001.000100")

    pipeline.handle(ctx)

    decision = parts["sessions"].resolve(
        SessionKey(scope="channel", key="D1"), engine="fake-engine"
    )
    assert decision.session_id == "엔진발급"
    assert decision.resume is True


def test_dm_continues_same_session_even_if_ts_differs() -> None:
    pipeline, parts = build_pipeline(
        responses=[ok_response(session_id="엔진발급"), ok_response(session_id="엔진발급")]
    )
    pipeline.handle(make_ctx(channel="D1", user="U1", thread_ts="1700000001.000100"))
    pipeline.handle(make_ctx(channel="D1", user="U1", thread_ts="1700000002.000200"))

    thread_rec = parts["sessions"]._store.get(
        SessionKey(scope="thread", key="D1:1700000001.000100")
    )
    assert thread_rec is None


def test_general_channel_is_still_thread_scope() -> None:
    pipeline, parts = build_pipeline(responses=[ok_response(session_id="엔진발급")])
    ctx = make_ctx(channel="C1", user="U1", thread_ts="1700000001.000100")

    pipeline.handle(ctx)

    decision = parts["sessions"].resolve(
        SessionKey(scope="thread", key="C1:1700000001.000100"), engine="fake-engine"
    )
    assert decision.session_id == "엔진발급"
