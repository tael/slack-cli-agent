"""DM session scope.

A DM has no threads; every message is a top-level message with its own ts, so
thread scope would open a new session per message. A DM must continue its
session in channel scope whether or not any scope is configured.
"""

from __future__ import annotations

from test_pipeline import build_pipeline, make_ctx, ok_response

from slack_cli_agent.session.ports import SessionKey


def test_DM은_설정없어도_채널스코프로_세션이_이어진다() -> None:
    pipeline, parts = build_pipeline(responses=[ok_response(session_id="엔진발급")])
    ctx = make_ctx(channel="D1", user="U1", thread_ts="1700000001.000100")

    pipeline.handle(ctx)

    # 채널 스코프 키에 세션이 저장돼 다음 요청이 이어받을 수 있다.
    decision = parts["sessions"].resolve(
        SessionKey(scope="channel", key="D1"), engine="fake-engine"
    )
    assert decision.session_id == "엔진발급"
    assert decision.resume is True


def test_DM은_ts가_달라도_같은_세션으로_이어진다() -> None:
    # 같은 DM 의 두 번째 메시지는 ts 가 다르지만 같은 채널 세션을 이어야 한다.
    pipeline, parts = build_pipeline(
        responses=[ok_response(session_id="엔진발급"), ok_response(session_id="엔진발급")]
    )
    pipeline.handle(make_ctx(channel="D1", user="U1", thread_ts="1700000001.000100"))
    pipeline.handle(make_ctx(channel="D1", user="U1", thread_ts="1700000002.000200"))

    thread_rec = parts["sessions"]._store.get(
        SessionKey(scope="thread", key="D1:1700000001.000100")
    )
    assert thread_rec is None


def test_일반_채널은_여전히_스레드_스코프다() -> None:
    pipeline, parts = build_pipeline(responses=[ok_response(session_id="엔진발급")])
    ctx = make_ctx(channel="C1", user="U1", thread_ts="1700000001.000100")

    pipeline.handle(ctx)

    decision = parts["sessions"].resolve(
        SessionKey(scope="thread", key="C1:1700000001.000100"), engine="fake-engine"
    )
    assert decision.session_id == "엔진발급"
