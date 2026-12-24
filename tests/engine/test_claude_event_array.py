"""The CLI emits an array of [system, assistant, result] events rather than a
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


def test_reads_result_from_event_array() -> None:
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


def test_reads_failure_in_event_array_too() -> None:
    stdout = json.dumps([
        {"type": "system", "subtype": "init"},
        result_event(is_error=True, subtype="error_max_turns", result=""),
    ], ensure_ascii=False)

    response = engine().parse(stdout, "", 0)

    assert not response.ok
    assert response.failure_reason == "is_error"


def test_a_single_object_is_read_as_is() -> None:
    response = engine().parse(json.dumps(result_event(), ensure_ascii=False), "", 0)

    assert response.ok
    assert response.body == "2입니다."


def test_without_result_event_it_is_bad_json() -> None:
    stdout = json.dumps([{"type": "system", "subtype": "init"}], ensure_ascii=False)

    response = engine().parse(stdout, "", 0)

    assert not response.ok
    assert response.failure_reason == "bad_json"


HANDOFF = "마메치에게 맡겼습니다.\n[[RECIPIENT:BOT:U0EXAMPLE01]]"


def test_silence_after_recipient_marker_answer_uses_earlier_answer_as_final() -> None:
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


def test_previous_answer_without_recipient_marker_leaves_silence_as_is() -> None:
    stdout = json.dumps([
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "중간 메모"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "[[침묵]]"}]}},
        result_event(result="[[침묵]]"),
    ], ensure_ascii=False)

    assert engine().parse(stdout, "", 0).body == "[[침묵]]"


def test_non_silent_final_answer_is_not_replaced_by_earlier_answer() -> None:
    stdout = json.dumps([
        {"type": "assistant", "message": {"content": [{"type": "text", "text": HANDOFF}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "최종 답"}]}},
        result_event(result="최종 답"),
    ], ensure_ascii=False)

    assert engine().parse(stdout, "", 0).body == "최종 답"


def test_previous_answer_silent_means_silent() -> None:
    stdout = json.dumps([
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "[[침묵]]\n[[RECIPIENT:OWNER]]"}]}},
        result_event(result="[[침묵]]"),
    ], ensure_ascii=False)

    assert engine().parse(stdout, "", 0).body == "[[침묵]]"


def test_reads_usage_limit_of_failure_ended_as_event_array() -> None:
    """A nonzero exit whose array ends in a 429 result is a usage limit, the
    same as the single-object shape, so the fallback switch happens."""
    stdout = json.dumps([
        {"type": "system", "subtype": "init"},
        result_event(is_error=True, api_error_status=429, result="limit reached"),
    ], ensure_ascii=False)

    response = engine().parse(stdout, "", 1)

    assert response.failure_reason == "usage_limit"


def test_failure_ending_in_a_stream_json_line_also_salvages_the_session() -> None:
    stdout = "\n".join([
        json.dumps({"type": "system", "subtype": "init"}),
        json.dumps(result_event(is_error=True, subtype="error_during_execution", result="")),
    ])

    response = engine().parse(stdout, "", 1)

    assert response.failure_reason == "nonzero_exit"
    assert response.session_id == "sess-abc"
    assert response.turns == 1


def lines(*events: dict[str, object]) -> str:
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n"


def test_reads_result_from_one_event_per_line() -> None:
    stdout = lines(
        {"type": "system", "subtype": "init", "session_id": "sess-abc"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "2입니다."}]}},
        result_event(),
    )

    response = engine().parse(stdout, "", 0)

    assert response.ok
    assert response.body == "2입니다."


def test_silence_recovery_reads_one_event_per_line_too() -> None:
    stdout = lines(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": HANDOFF}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "[[침묵]]"}]}},
        result_event(result="[[침묵]]"),
    )

    assert engine().parse(stdout, "", 0).body == HANDOFF


def stream_engine(**options: object) -> ClaudeEngine:
    profile = Profile.from_dict({
        "name": "t",
        "primary_engine": {"type": "claude", "binary": "claude", "model": "claude-opus-5",
                           "options": {"sdk": False, **options}},
        "state_dir": "/tmp/engine-parse-test",
    })
    return ClaudeEngine(profile, RuntimeSettings())


def test_result_is_final_only_for_a_successful_non_silent_answer() -> None:
    target = engine()

    assert target.result_is_final(lines(result_event()))
    assert not target.result_is_final(lines(result_event(is_error=True)))
    assert not target.result_is_final(lines(result_event(result="")))
    assert not target.result_is_final(lines(result_event(result="[[침묵]]")))


def test_stream_json_flags_follow_the_profile_option() -> None:
    from engine_support import build_request as _request

    on = stream_engine(stream_json=True).output_format_args(_request())
    assert on == ["--output-format", "stream-json", "--verbose"]
    assert stream_engine().output_format_args(_request()) == ["--output-format", "json"]
    assert stream_engine(stream_json="true").output_format_args(_request()) == ["--output-format", "json"]


def test_an_interactive_turn_keeps_json_output_and_its_transport() -> None:
    import dataclasses

    from engine_support import build_request as _request

    target = stream_engine(stream_json=True, dm_session="interactive")
    request = dataclasses.replace(_request(), interactive_session=True)

    assert target.output_format_args(request) == ["--output-format", "json"]
    assert type(target.transport_for(request)).__name__ == "InteractiveTransport"
    assert type(stream_engine(stream_json=True).transport_for(_request())).__name__ == "StreamJsonTransport"
    assert stream_engine().transport_for(_request()) is None
