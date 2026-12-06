"""claude -p --output-format json 이 이벤트 배열을 내는 경우.

The CLI emits an array of [system, assistant, result] events rather than a
single object; a dict-only parser would fail with bad_json.
"""

from __future__ import annotations

import json

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.claude import ClaudeEngine


def engine() -> ClaudeEngine:
    profile = Profile.from_dict({
        "name": "t",
        "primary_engine": {"type": "claude", "binary": "claude", "model": "claude-opus-5"},
        "state_dir": "/tmp/engine-parse-test",
    })
    return ClaudeEngine(profile, RuntimeSettings())


def result_event(**overrides: object) -> dict[str, object]:
    event: dict[str, object] = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "2입니다.",
        "session_id": "sess-abc",
        "num_turns": 1,
        "usage": {"input_tokens": 2, "output_tokens": 7},
    }
    event.update(overrides)
    return event


def test_이벤트_배열에서_result_를_읽는다() -> None:
    stdout = json.dumps([
        {"type": "system", "subtype": "init", "session_id": "sess-abc", "model": "claude-opus-5"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "2입니다."}]}},
        result_event(),
    ], ensure_ascii=False)

    response = engine().parse(stdout, "", 0)

    assert response.ok
    assert response.body == "2입니다."
    assert response.session_id == "sess-abc"
    assert response.turns == 1


def test_이벤트_배열의_실패도_읽는다() -> None:
    stdout = json.dumps([
        {"type": "system", "subtype": "init"},
        result_event(is_error=True, subtype="error_max_turns", result=""),
    ], ensure_ascii=False)

    response = engine().parse(stdout, "", 0)

    assert not response.ok
    assert response.failure_reason == "is_error"


def test_단일_객체도_그대로_읽는다() -> None:
    response = engine().parse(json.dumps(result_event(), ensure_ascii=False), "", 0)

    assert response.ok
    assert response.body == "2입니다."


def test_result_이벤트가_없으면_bad_json() -> None:
    stdout = json.dumps([{"type": "system", "subtype": "init"}], ensure_ascii=False)

    response = engine().parse(stdout, "", 0)

    assert not response.ok
    assert response.failure_reason == "bad_json"


HANDOFF = "마메치에게 맡겼습니다.\n[[RECIPIENT:BOT:U0BS6LBPHJ6]]"


def test_수신자_표식_답_뒤의_침묵은_앞_답을_최종_답으로_쓴다() -> None:
    stdout = json.dumps([
        {"type": "system", "subtype": "init", "session_id": "sess-abc"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": HANDOFF}]}},
        {"type": "user", "message": {"content": "<task-notification>done</task-notification>"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "[[침묵]]"}]}},
        result_event(result="[[침묵]]"),
    ], ensure_ascii=False)

    response = engine().parse(stdout, "", 0)

    assert response.ok
    assert response.body == HANDOFF


def test_앞_답에_수신자_표식이_없으면_침묵이_그대로_남는다() -> None:
    stdout = json.dumps([
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "중간 메모"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "[[침묵]]"}]}},
        result_event(result="[[침묵]]"),
    ], ensure_ascii=False)

    assert engine().parse(stdout, "", 0).body == "[[침묵]]"


def test_침묵이_아닌_최종_답은_앞_답으로_바뀌지_않는다() -> None:
    stdout = json.dumps([
        {"type": "assistant", "message": {"content": [{"type": "text", "text": HANDOFF}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "최종 답"}]}},
        result_event(result="최종 답"),
    ], ensure_ascii=False)

    assert engine().parse(stdout, "", 0).body == "최종 답"


def test_앞_답도_침묵이면_침묵이다() -> None:
    stdout = json.dumps([
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "[[침묵]]\n[[RECIPIENT:OWNER]]"}]}},
        result_event(result="[[침묵]]"),
    ], ensure_ascii=False)

    assert engine().parse(stdout, "", 0).body == "[[침묵]]"


def test_이벤트_배열로_끝난_실패의_사용_한도도_읽는다() -> None:
    """A nonzero exit whose array ends in a 429 result is a usage limit, the
    same as the single-object shape, so the fallback switch happens."""
    stdout = json.dumps([
        {"type": "system", "subtype": "init"},
        result_event(is_error=True, api_error_status=429, result="limit reached"),
    ], ensure_ascii=False)

    response = engine().parse(stdout, "", 1)

    assert response.failure_reason == "usage_limit"


def test_stream_json_줄로_끝난_실패도_세션을_건진다() -> None:
    stdout = "\n".join([
        json.dumps({"type": "system", "subtype": "init"}),
        json.dumps(result_event(is_error=True, subtype="error_during_execution", result="")),
    ])

    response = engine().parse(stdout, "", 1)

    assert response.failure_reason == "nonzero_exit"
    assert response.session_id == "sess-abc"
    assert response.turns == 1
