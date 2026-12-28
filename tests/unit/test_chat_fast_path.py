"""A short owner message that needs no work is answered by one tool-less call; the rest keeps the usual path."""

from __future__ import annotations

from typing import Any

import pytest
from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.core.chat_call import CHAT, is_chat_message
from slack_cli_agent.core.fast_ack_wiring import skip_chat_messages
from slack_cli_agent.core.greeting import HANDOFF, HANDOFF_REASON, read_result
from slack_cli_agent.core.oneshot_claude import OneShotResult
from slack_cli_agent.session.awaiting import SqliteAwaitingStore

RESULT = '{"type": "result", "is_error": false, "result": "%s", "usage": {"input_tokens": 1, "output_tokens": 1}}'
HISTORY = "[10:00:00 UOWNER]\n둘 중 뭐가 나아"


def _pipeline(reply: str, history: str = HISTORY, **kwargs: Any) -> tuple[Any, dict[str, Any], list[str]]:
    pipeline, parts = build_pipeline(responses=[ok_response("엔진 답"), ok_response("엔진 답")], **kwargs)
    prompts: list[str] = []

    def chat(prompt: str) -> Any:
        prompts.append(prompt)
        return read_result(OneShotResult(stdout=RESULT % reply, returncode=0), CHAT)

    pipeline._greeting._chat = chat
    pipeline._greeting._transcript.thread_transcript = lambda *args, **kw: history
    return pipeline, parts, prompts


def _ctx(**overrides: Any) -> Any:
    base = {"channel": "C1", "user": "UOWNER", "text": "그 둘은 뭐가 다른 거야?", "ts": "1700000002.000100",
            "thread_ts": "1700000001.000100"}
    return make_ctx(**{**base, **overrides})


def _posted(parts: dict[str, Any]) -> list[str]:
    return [p["text"] for p in parts["publisher"].posted]


def test_an_owner_question_is_answered_from_the_conversation_without_the_engine() -> None:
    pipeline, parts, prompts = _pipeline("앞의 것이 빠름")
    assert pipeline.handle(_ctx()).ok
    assert _posted(parts) == ["앞의 것이 빠름"] and not parts["runner"].calls
    assert "둘 중 뭐가 나아" in prompts[0] and "뭐가 다른" in prompts[0]
    assert parts["audit"].records[-1]["fast_path"] == "chat"


def test_a_handoff_posts_nothing_and_takes_the_engine() -> None:
    pipeline, parts, _ = _pipeline(HANDOFF)
    pipeline.handle(_ctx())
    assert _posted(parts) == ["엔진 답"]
    fallback = [r for r in parts["audit"].incidents if r["kind"] == "chat_fallback"]
    assert [r["reason"] for r in fallback] == [HANDOFF_REASON]


@pytest.mark.parametrize("overrides", [
    {"user": "U1"},
    {"from_bot": True},
    {"unaddressed": True},
    {"files": ({"name": "a.txt"},)},
    {"text": "그거 다시 확인해줘"},
    {"text": "1번"},
])
def test_other_messages_make_no_short_call(overrides: dict[str, Any]) -> None:
    pipeline, _, prompts = _pipeline("답")
    pipeline.handle(_ctx(**overrides))
    assert prompts == []


def test_a_thread_waiting_for_a_decision_or_unread_takes_the_engine(database: Any) -> None:
    awaiting = SqliteAwaitingStore(database, now=lambda: 1000.0)
    awaiting.set_awaiting("C1", "1700000001.000100", True)
    for kwargs in ({"awaiting": awaiting}, {"history": ""}):
        pipeline, parts, prompts = _pipeline("답", **kwargs)
        pipeline.handle(_ctx())
        assert prompts == [] and len(parts["runner"].calls) == 1


@pytest.mark.parametrize("text", ["응", "ㅇㅇ", "해봐", "2번", "https://a.b 이거 어때", "가" * 200, "안녕"])
def test_approvals_links_long_text_and_greetings_are_not_chat(text: str) -> None:
    assert not is_chat_message(_ctx(text=text))


def test_a_chat_message_gets_no_first_reply_and_a_work_request_keeps_it() -> None:
    posted: Any = object()
    target = skip_chat_messages(lambda ctx: posted)
    assert target(_ctx()) is None
    assert target(_ctx(text="배포 로그 확인해줘")) is posted
