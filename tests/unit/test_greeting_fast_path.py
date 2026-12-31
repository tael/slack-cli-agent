"""A greeting-only owner DM is answered by one tool-less call; everything else keeps the usual path."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fake_exec import SDK_CONNECT, write_fake
from pipeline_builders import build_pipeline, make_ctx, ok_response
from test_outbound_redaction import SLACK_BOT, FakeClient, _publisher, _sent_text

from slack_cli_agent.core.greeting import (
    MAX_PROMPT_BYTES,
    RULES,
    GreetingCall,
    prewarm_audit_fields,
    read_result,
    system_prompt,
)
from slack_cli_agent.core.oneshot_claude import OneShotResult
from slack_cli_agent.core.spawn import InlineTaskSpawner
from slack_cli_agent.core.standby_call import (
    MAX_AGE_SEC,
    MISS_COMMAND,
    MISS_DEAD,
    MISS_ENV,
    MISS_EXPIRED,
    MISS_NOT_OPEN,
    Standby,
)
from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.engine.environment import TMP_MAX_AGE_SEC, prune_bot_tmp
from slack_cli_agent.session.awaiting import SqliteAwaitingStore

GREETING = '{"type": "result", "is_error": false, "result": "%s", "usage": {"input_tokens": 1, "output_tokens": 1}}'


def _reply(body: str = "반가움") -> EngineResponse:
    return read_result(OneShotResult(stdout=GREETING % body, returncode=0))


def _pipeline(reply: EngineResponse, **kwargs: Any) -> tuple[Any, dict[str, Any]]:
    pipeline, parts = build_pipeline(responses=[ok_response("엔진 답"), ok_response("엔진 답")], **kwargs)
    pipeline._greeting._greeting = lambda text: reply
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


#: Answers one prompt with its own process id.
FAKE_CLAUDE = SDK_CONNECT + r"""
read -r line || exit 0
printf '{"type": "result", "is_error": false, "result": "pid %s"}\n' "$$"
"""


@pytest.fixture
def call(tmp_path: Path) -> Iterator[GreetingCall]:
    binary = write_fake(tmp_path / "claude", FAKE_CLAUDE)
    persona = tmp_path / "PERSONA.md"
    persona.write_text("# 정체\n", encoding="utf-8")
    env = {"PATH": "/usr/bin:/bin"}
    greeting = GreetingCall(
        persona=persona, workdir=tmp_path / "work", environment=lambda: env, serving=lambda: "claude",
        binary=lambda: binary,
    )
    greeting.standby = Standby(greeting._standby_spec, spawner=InlineTaskSpawner())
    yield greeting
    greeting.close()


def _held_pid(call: GreetingCall) -> int:
    held = call.standby._held
    assert held is not None
    return held.run.pid


def test_a_waiting_process_answers_once_and_the_next_greeting_gets_another(call: GreetingCall) -> None:
    call.open()
    for _ in range(2):
        waiting = _held_pid(call)
        response = call("안녕?")
        assert response.body == f"pid {waiting}"
        assert prewarm_audit_fields(response) == {"fast_path_prewarm": True}
        assert _held_pid(call) != waiting


@pytest.mark.parametrize("reason", [MISS_EXPIRED, MISS_DEAD, MISS_COMMAND, MISS_ENV])
def test_a_process_that_no_longer_fits_is_dropped_for_a_new_one(call: GreetingCall, reason: str) -> None:
    call.open()
    held = call.standby._held
    assert held is not None
    if reason == MISS_EXPIRED:
        call.standby._now = lambda: held.started_at + MAX_AGE_SEC
    elif reason == MISS_DEAD:
        held.run.cancel()
    elif reason == MISS_COMMAND:
        call.persona.write_text("# 다른 정체\n", encoding="utf-8")
    else:
        call.environment = lambda: {"PATH": "/usr/bin:/bin", "ACCOUNT": "other"}
    response = call("안녕?")
    assert response.ok and response.body != f"pid {held.run.pid}" and not held.run.alive()
    assert prewarm_audit_fields(response) == {"fast_path_prewarm": False, "fast_path_prewarm_miss": reason}


def test_close_ends_the_waiting_process_and_starts_no_other(call: GreetingCall) -> None:
    call.open()
    held = call.standby._held
    assert held is not None
    call.close()
    assert not held.run.alive()
    call.standby._renew()
    assert call.standby._held is None


def test_nothing_waits_unless_the_worker_opened_it(call: GreetingCall) -> None:
    response = call("안녕?")
    assert response.ok and prewarm_audit_fields(response)["fast_path_prewarm_miss"] == MISS_NOT_OPEN
    assert call.standby._held is None


def test_the_daily_tmp_prune_keeps_the_directory_a_process_is_started_in(call: GreetingCall, tmp_path: Path) -> None:
    bot_tmp = tmp_path / "tmp"
    call.workdir = bot_tmp / "greeting"
    call.workdir.mkdir(parents=True)
    old = time.time() - TMP_MAX_AGE_SEC - 60
    os.utime(call.workdir, (old, old))

    def environment() -> dict[str, str]:
        prune_bot_tmp(bot_tmp)
        return {"PATH": "/usr/bin:/bin"}

    call.environment = environment
    call.open()
    waiting = _held_pid(call)
    assert (bot_tmp / ".last-prune").exists() and call.workdir.is_dir()
    assert call("안녕?").body == f"pid {waiting}"
