"""A greeting-only owner DM is answered by one tool-less call; everything else keeps the usual path."""

from __future__ import annotations

from typing import Any

import pytest
from test_outbound_redaction import SLACK_BOT, FakeClient, _publisher, _sent_text
from test_pipeline import build_pipeline, make_ctx, ok_response

from slack_cli_agent.core.greeting import MAX_PROMPT_BYTES, RULES, read_result, system_prompt
from slack_cli_agent.core.oneshot_claude import OneShotResult
from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.session.awaiting import SqliteAwaitingStore

GREETING = '{"type": "result", "is_error": false, "result": "%s", "usage": {"input_tokens": 1, "output_tokens": 1}}'


def _reply(body: str = "반가움") -> EngineResponse:
    return read_result(OneShotResult(stdout=GREETING % body, returncode=0))


def _pipeline(reply: EngineResponse, **kwargs: Any) -> tuple[Any, dict[str, Any]]:
    pipeline, parts = build_pipeline(responses=[ok_response("엔진 답"), ok_response("엔진 답")], **kwargs)
    pipeline._greeting = lambda text: reply
    return pipeline, parts


def _dm(**overrides: Any) -> Any:
    return make_ctx(**{"channel": "D1", "user": "UOWNER", "text": "안녕?", **overrides})


def test_owner_greeting_is_answered_without_the_engine_and_told_to_the_next_turn() -> None:
    pipeline, parts = _pipeline(_reply())
    pipeline.handle(_dm(text="작업 요청", ts="1700000001.000100"))
    outcome = pipeline.handle(_dm(ts="1700000002.000100"))

    assert outcome.ok and [p["text"] for p in parts["publisher"].posted] == ["엔진 답", "반가움"]
    assert len(parts["runner"].calls) == 1
    assert parts["audit"].records[-1]["fast_path"] == "greeting"

    pipeline.handle(_dm(text="다음 요청", ts="1700000003.000100"))
    following = parts["runner"].calls[-1]
    assert following.resume and "반가움" in following.prompt


@pytest.mark.parametrize("overrides", [
    {"text": "안녕? 일정 알려줘"},
    {"user": "U1"},
    {"channel": "C1"},
    {"files": ({"name": "a.txt"},)},
])
def test_anything_but_a_bare_owner_dm_greeting_takes_the_engine(overrides: dict[str, Any]) -> None:
    pipeline, parts = _pipeline(_reply())
    pipeline.handle(_dm(**overrides))
    assert [p["text"] for p in parts["publisher"].posted] == ["엔진 답"]


def test_a_question_left_open_by_the_last_turn_takes_the_engine(database: Any) -> None:
    awaiting = SqliteAwaitingStore(database, now=lambda: 1000.0)
    awaiting.set_awaiting("D1", "1699999999.000100", True)
    pipeline, parts = _pipeline(_reply(), awaiting=awaiting)
    pipeline.handle(_dm())
    assert len(parts["runner"].calls) == 1


@pytest.mark.parametrize("result", [
    OneShotResult(timed_out=True),
    OneShotResult(stdout=GREETING % "<@U2> 안녕", returncode=0),
])
def test_a_failed_call_falls_back_once_and_posts_one_answer(result: OneShotResult) -> None:
    pipeline, parts = _pipeline(read_result(result))
    pipeline.handle(_dm())
    assert len(parts["runner"].calls) == 1
    assert [p["text"] for p in parts["publisher"].posted] == ["엔진 답"]


def test_a_secret_in_the_reply_is_masked_before_the_post() -> None:
    client = FakeClient()
    publisher: Any = _publisher(client)
    pipeline, _ = _pipeline(_reply(f"안녕 {SLACK_BOT}"), publisher=publisher)
    pipeline.handle(_dm())
    assert client.calls and SLACK_BOT not in _sent_text(client)


def test_the_prompt_stays_within_its_limit_and_keeps_the_turn_rules() -> None:
    prompt = system_prompt("# 정체\n" + "가나다라\n" * 2000)
    assert len(prompt.encode()) <= MAX_PROMPT_BYTES
    assert prompt.startswith("# 정체") and prompt.endswith(RULES)
