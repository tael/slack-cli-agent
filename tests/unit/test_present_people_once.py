"""A turn reads who is present in its thread once, however many times it composes the prompt."""

from __future__ import annotations

from typing import Any

from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_support import swap


def _pipeline(tmp_path: Any, calls: list[tuple[str, str]], clock: list[float]) -> Any:
    def participants(channel: str, thread_ts: str) -> tuple[tuple[str, str], ...]:
        calls.append((channel, thread_ts))
        return (("갑", "<@U1>"),)

    pipeline, _ = build_pipeline(responses=[ok_response()], participants=participants, tmp_path=tmp_path)
    swap(pipeline, monotonic=lambda: clock[0])
    return pipeline


def test_the_same_turn_reads_the_thread_once(tmp_path: Any) -> None:
    calls: list[tuple[str, str]] = []
    pipeline = _pipeline(tmp_path, calls, [100.0])
    ctx = make_ctx()
    assert pipeline._people.present(ctx) == (("갑", "<@U1>"),)
    assert pipeline._people.present(ctx) == (("갑", "<@U1>"),)
    assert len(calls) == 1


def test_another_message_of_the_same_thread_reads_again(tmp_path: Any) -> None:
    calls: list[tuple[str, str]] = []
    pipeline = _pipeline(tmp_path, calls, [100.0])
    pipeline._people.present(make_ctx(ts="1700000001.000100"))
    pipeline._people.present(make_ctx(ts="1700000002.000100", thread_ts="1700000001.000100"))
    assert len(calls) == 2


def test_the_same_message_reads_again_once_the_turn_is_long_over(tmp_path: Any) -> None:
    calls: list[tuple[str, str]] = []
    clock = [100.0]
    pipeline = _pipeline(tmp_path, calls, clock)
    ctx = make_ctx()
    pipeline._people.present(ctx)
    clock[0] += 60.0
    pipeline._people.present(ctx)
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
    assert pipeline._people.present(ctx) == ()
    assert pipeline._people.present(ctx) == (("갑", "<@U1>"),)


class TestPrefetchAtTurnStart:
    def test_the_prefetch_returns_before_the_slack_read_ends_and_the_compose_joins_it(self, tmp_path: Any) -> None:
        import threading

        gate = threading.Event()
        calls: list[str] = []

        def participants(channel: str, thread_ts: str) -> tuple[tuple[str, str], ...]:
            calls.append(threading.current_thread().name)
            gate.wait(5.0)
            return (("갑", "<@U1>"),)

        pipeline, _ = build_pipeline(responses=[ok_response()], participants=participants, tmp_path=tmp_path)
        ctx = make_ctx()
        pipeline._people.prefetch(ctx)
        threading.Timer(0.2, gate.set).start()
        assert pipeline._people.present(ctx) == (("갑", "<@U1>"),)
        assert len(calls) == 1
        assert calls[0] != threading.main_thread().name

    def test_a_failed_prefetch_is_read_again_by_the_compose(self, tmp_path: Any) -> None:
        attempts: list[int] = []

        def participants(channel: str, thread_ts: str) -> tuple[tuple[str, str], ...]:
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("slack down")
            return (("갑", "<@U1>"),)

        pipeline, _ = build_pipeline(responses=[ok_response()], participants=participants, tmp_path=tmp_path)
        ctx = make_ctx()
        pipeline._people.prefetch(ctx)
        assert pipeline._people.present(ctx) == ()
        assert pipeline._people.present(ctx) == (("갑", "<@U1>"),)

    def test_a_turn_reads_the_thread_once_from_start_to_prompt(self, tmp_path: Any) -> None:
        calls: list[str] = []

        def participants(channel: str, thread_ts: str) -> tuple[tuple[str, str], ...]:
            calls.append(thread_ts)
            return (("갑", "<@U1>"),)

        pipeline, _ = build_pipeline(responses=[ok_response()], participants=participants, tmp_path=tmp_path)
        pipeline.handle(make_ctx())
        assert len(calls) == 1


def test_a_stalled_lookup_delays_the_turn_only_up_to_the_wait_limit(tmp_path: Any, monkeypatch: Any) -> None:
    import threading

    from slack_cli_agent.core import present_people

    monkeypatch.setattr(present_people, "_PEOPLE_WAIT_SEC", 0.05, raising=False)
    gate = threading.Event()
    calls: list[str] = []

    def participants(channel: str, thread_ts: str) -> tuple[tuple[str, str], ...]:
        calls.append(thread_ts)
        gate.wait(5.0)
        return (("갑", "<@U1>"),)

    clock = [100.0]
    pipeline, _ = build_pipeline(responses=[ok_response()], participants=participants, tmp_path=tmp_path)
    swap(pipeline, monotonic=lambda: clock[0])
    ctx = make_ctx()
    try:
        assert pipeline._people.present(ctx) == ()
        clock[0] += 60.0
        assert pipeline._people.present(ctx) == ()
        assert len(calls) == 1
    finally:
        gate.set()
