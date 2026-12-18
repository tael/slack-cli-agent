from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from slack_cli_agent.observability.langfuse_stage_spans import (
    TURN_SPAN_NAME,
    StageSpanPublisher,
    build_stage_spans,
    build_turn_span,
    turn_trace_id,
)

START = 1_800_000_000.5
STAGES = {"turn_basis": 0.5, "retrieval": 1.0, "engine": 2.0, "post": 0.25, "total_sec": 3.75}
TRACE = "a" * 32


def _env_file(tmp_path: Path) -> Path:
    path = tmp_path / "langfuse.env"
    path.write_text(
        "LANGFUSE_PUBLIC_KEY=pk-x\nLANGFUSE_SECRET_KEY=sk-x\nLANGFUSE_BASE_URL=http://lf.test:3100\n",
    )
    return path


def _publisher(tmp_path: Path, posts: list, **kwargs) -> StageSpanPublisher:
    return StageSpanPublisher(
        enabled=True,
        env_file=str(_env_file(tmp_path)),
        http_post=lambda url, headers, body: posts.append((url, headers, body)),
        spawn=lambda fn: fn(),
        **kwargs,
    )


def test_trace_id_is_32_hex_and_stable_per_request() -> None:
    first = turn_trace_id("C1", "1700.01", START)
    assert len(first) == 32 and int(first, 16) > 0
    assert first == turn_trace_id("C1", "1700.01", START)
    assert first != turn_trace_id("C1", "1700.02", START)
    assert first != turn_trace_id("C2", "1700.01", START)


def test_turn_span_covers_receipt_to_post() -> None:
    span = build_turn_span(TRACE, START, STAGES)
    assert span["name"] == TURN_SPAN_NAME
    assert "parentSpanId" not in span
    assert int(span["startTimeUnixNano"]) == int(START * 1e9)
    assert int(span["endTimeUnixNano"]) == int((START + 3.75) * 1e9)


def test_stage_spans_are_contiguous_children_of_the_turn_span() -> None:
    turn = build_turn_span(TRACE, START, STAGES)
    spans = build_stage_spans(TRACE, START, STAGES)
    assert [s["name"] for s in spans] == ["bot.turn_basis", "bot.retrieval", "bot.engine", "bot.post"]
    assert {s["parentSpanId"] for s in spans} == {turn["spanId"]}
    assert {s["traceId"] for s in spans} == {TRACE}
    starts = [int(s["startTimeUnixNano"]) for s in spans]
    ends = [int(s["endTimeUnixNano"]) for s in spans]
    assert starts[0] == int(START * 1e9)
    assert starts[1:] == ends[:-1]
    assert ends[-1] == int(turn["endTimeUnixNano"])


def test_span_ids_are_stable_so_a_resend_replaces() -> None:
    first = build_stage_spans(TRACE, START, STAGES)
    again = build_stage_spans(TRACE, START, STAGES)
    assert [s["spanId"] for s in first] == [s["spanId"] for s in again]
    ids = {s["spanId"] for s in first} | {build_turn_span(TRACE, START, STAGES)["spanId"]}
    assert len(ids) == len(first) + 1
    assert all(len(i) == 16 for i in ids)


def test_publish_sends_turn_and_stage_spans_in_one_post(tmp_path: Path) -> None:
    posts: list = []
    _publisher(tmp_path, posts).publish("C1", "1700.01", START, STAGES)
    assert len(posts) == 1
    url, headers, body = posts[0]
    assert url == "http://lf.test:3100/api/public/otel/v1/traces"
    assert headers["Authorization"].startswith("Basic ")
    spans = body["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert spans[0]["name"] == TURN_SPAN_NAME
    assert {x["traceId"] for x in spans} == {turn_trace_id("C1", "1700.01", START)}
    assert len(spans) == 5
    json.dumps(body)


def test_disabled_publisher_does_nothing(tmp_path: Path) -> None:
    posts: list = []
    publisher = _publisher(tmp_path, posts)
    publisher._enabled = False
    publisher.publish("C1", "1700.01", START, STAGES)
    assert not posts


def test_every_failure_is_swallowed(tmp_path: Path) -> None:
    def boom(*args, **kwargs):
        raise OSError("down")

    StageSpanPublisher(
        enabled=True, env_file=str(_env_file(tmp_path)), http_post=boom, spawn=lambda fn: fn()
    ).publish("C1", "1700.01", START, STAGES)
    StageSpanPublisher(
        enabled=True, env_file=str(tmp_path / "absent.env"), http_post=boom, spawn=lambda fn: fn()
    ).publish("C1", "1700.01", START, STAGES)


def test_missing_credentials_send_nothing(tmp_path: Path) -> None:
    posts: list = []
    publisher = _publisher(tmp_path, posts)
    publisher._env_file = str(tmp_path / "keyless.env")
    Path(publisher._env_file).write_text("LANGFUSE_BASE_URL=http://x\n")
    publisher.publish("C1", "1700.01", START, STAGES)
    assert not posts


def test_default_spawn_runs_off_the_calling_thread(tmp_path: Path) -> None:
    seen: list[int] = []
    done = threading.Event()

    def post(*args) -> None:
        seen.append(threading.get_ident())
        done.set()

    StageSpanPublisher(enabled=True, env_file=str(_env_file(tmp_path)), http_post=post).publish(
        "C1", "1700.01", START, STAGES
    )
    assert done.wait(5)
    assert seen[0] != threading.get_ident()


def test_a_spawn_failure_never_reaches_the_caller(tmp_path: Path) -> None:
    def no_thread(fn) -> None:
        raise RuntimeError("can't start new thread")

    StageSpanPublisher(enabled=True, env_file=str(_env_file(tmp_path)), spawn=no_thread).publish(
        "C1", "1700.01", START, STAGES
    )


def test_stalled_otlp_keeps_sender_threads_bounded(tmp_path: Path) -> None:
    release = threading.Event()
    started = threading.Event()

    def stalled_post(*args) -> None:
        started.set()
        release.wait(10)

    publisher = StageSpanPublisher(
        enabled=True, env_file=str(_env_file(tmp_path)), http_post=stalled_post
    )
    before = threading.active_count()
    try:
        for i in range(60):
            publisher.publish("C1", f"1700.{i:02d}", START, STAGES)
        assert started.wait(5)
        assert threading.active_count() - before <= 8
        assert publisher.dropped > 0
    finally:
        release.set()


def test_publish_does_not_block_while_otlp_is_stalled(tmp_path: Path) -> None:
    import time

    release = threading.Event()

    def stalled_post(*args: Any) -> None:
        release.wait(10)

    publisher = StageSpanPublisher(
        enabled=True,
        env_file=str(_env_file(tmp_path)),
        http_post=stalled_post,
    )
    begin = time.monotonic()
    try:
        for i in range(30):
            publisher.publish("C1", f"1800.{i:02d}", START, STAGES)
        assert time.monotonic() - begin < 2
    finally:
        release.set()


def test_child_spans_never_outlast_the_turn_span_after_rounding() -> None:
    stages = {"a": 0.001, "b": 0.001, "total_sec": 0.001}
    turn = build_turn_span(TRACE, START, stages)
    children = build_stage_spans(TRACE, START, stages)
    assert max(int(c["endTimeUnixNano"]) for c in children) <= int(turn["endTimeUnixNano"])


def test_turn_end_matches_last_child_end_for_awkward_floats() -> None:
    stages = {"a": 0.1, "b": 0.2, "c": 0.7000000001, "total_sec": 0.5}
    turn = build_turn_span(TRACE, START, stages)
    children = build_stage_spans(TRACE, START, stages)
    assert int(turn["endTimeUnixNano"]) >= int(children[-1]["endTimeUnixNano"])


def test_thread_start_failure_is_counted_as_dropped(monkeypatch) -> None:
    import pytest

    from slack_cli_agent.observability.langfuse_stage_spans import BoundedSpawner

    def no_start(self) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", no_start)
    spawner = BoundedSpawner(limit=1)
    with pytest.raises(RuntimeError):
        spawner(lambda: None)
    assert spawner.dropped == 1
    with pytest.raises(RuntimeError):
        spawner(lambda: None)
