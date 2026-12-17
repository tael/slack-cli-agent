"""A turn reads who is present in its thread once, however many times it composes the prompt."""

from __future__ import annotations

from typing import Any

from test_pipeline import build_pipeline, make_ctx, ok_response


def _pipeline(tmp_path: Any, calls: list[tuple[str, str]], clock: list[float]) -> Any:
    def participants(channel: str, thread_ts: str) -> tuple[tuple[str, str], ...]:
        calls.append((channel, thread_ts))
        return (("갑", "<@U1>"),)

    pipeline, _ = build_pipeline(responses=[ok_response()], participants=participants, tmp_path=tmp_path)
    pipeline._monotonic = lambda: clock[0]
    return pipeline


def test_the_same_turn_reads_the_thread_once(tmp_path: Any) -> None:
    calls: list[tuple[str, str]] = []
    pipeline = _pipeline(tmp_path, calls, [100.0])
    ctx = make_ctx()
    assert pipeline._present_people(ctx) == (("갑", "<@U1>"),)
    assert pipeline._present_people(ctx) == (("갑", "<@U1>"),)
    assert len(calls) == 1


def test_another_message_of_the_same_thread_reads_again(tmp_path: Any) -> None:
    calls: list[tuple[str, str]] = []
    pipeline = _pipeline(tmp_path, calls, [100.0])
    pipeline._present_people(make_ctx(ts="1700000001.000100"))
    pipeline._present_people(make_ctx(ts="1700000002.000100", thread_ts="1700000001.000100"))
    assert len(calls) == 2


def test_the_same_message_reads_again_once_the_turn_is_long_over(tmp_path: Any) -> None:
    calls: list[tuple[str, str]] = []
    clock = [100.0]
    pipeline = _pipeline(tmp_path, calls, clock)
    ctx = make_ctx()
    pipeline._present_people(ctx)
    clock[0] += 60.0
    pipeline._present_people(ctx)
    assert len(calls) == 2


def test_a_failed_lookup_is_not_remembered(tmp_path: Any) -> None:
    attempts: list[int] = []

    def participants(channel: str, thread_ts: str) -> tuple[tuple[str, str], ...]:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("slack down")
        return (("갑", "<@U1>"),)

    pipeline, _ = build_pipeline(responses=[ok_response()], participants=participants, tmp_path=tmp_path)
    ctx = make_ctx()
    assert pipeline._present_people(ctx) == ()
    assert pipeline._present_people(ctx) == (("갑", "<@U1>"),)
