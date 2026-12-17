from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from slack_cli_agent.observability.langfuse_stage_spans import (
    ROOT_SPAN_NAME,
    StageSpanPublisher,
    build_stage_spans,
)

START = 1_800_000_000.5
STAGES = {"turn_basis": 0.5, "retrieval": 1.0, "engine": 2.0, "post": 0.25, "total_sec": 3.75}
TRACE = "a" * 32
ROOT = "b" * 16


def _env_file(tmp_path: Path) -> Path:
    path = tmp_path / "langfuse.env"
    path.write_text(
        "LANGFUSE_PUBLIC_KEY=pk-x\nLANGFUSE_SECRET_KEY=sk-x\nLANGFUSE_BASE_URL=http://lf.test:3100\n",
    )
    return path


class _Harness:
    def __init__(self, tmp_path: Path, root_rows: list[str], root_end_micro: int = 0) -> None:
        self.queries: list[str] = []
        self.posts: list[tuple[str, dict, dict]] = []
        self.sleeps: list[float] = []
        self._rows = list(root_rows)
        self._root_end = root_end_micro
        self.clock = [0.0]
        self.publisher = StageSpanPublisher(
            enabled=True,
            env_file=str(_env_file(tmp_path)),
            query_command=("ch", "-q"),
            run=self._run,
            http_post=lambda url, headers, body: self.posts.append((url, headers, body)),
            sleep=self._sleep,
            monotonic=lambda: self.clock[0],
            spawn=lambda fn: fn(),
            find_timeout_sec=10,
            poll_sec=2,
        )

    def _sleep(self, sec: float) -> None:
        self.sleeps.append(sec)
        self.clock[0] += sec

    def _run(self, args, **kwargs):
        query = args[-1]
        self.queries.append(query)
        if query.lstrip().upper().startswith("SELECT"):
            row = self._rows.pop(0) if self._rows else ""
            return subprocess.CompletedProcess(args, 0, row, "")
        return subprocess.CompletedProcess(args, 0, "", "")


def _found(end_micro: int = 1_800_000_001_000_000) -> str:
    return f"proj1\t{TRACE}\t{ROOT}\t{end_micro}\n"


def test_stage_spans_are_contiguous_children_of_the_root() -> None:
    spans = build_stage_spans(TRACE, ROOT, START, STAGES)
    assert [s["name"] for s in spans] == [
        "bot.turn_basis",
        "bot.retrieval",
        "bot.engine",
        "bot.post",
    ]
    assert {s["parentSpanId"] for s in spans} == {ROOT}
    assert {s["traceId"] for s in spans} == {TRACE}
    starts = [int(s["startTimeUnixNano"]) for s in spans]
    ends = [int(s["endTimeUnixNano"]) for s in spans]
    assert starts[0] == int(START * 1e9)
    assert starts[1:] == ends[:-1]
    assert ends[-1] == int((START + 3.75) * 1e9)


def test_stage_span_ids_are_stable_so_a_resend_replaces() -> None:
    first = build_stage_spans(TRACE, ROOT, START, STAGES)
    again = build_stage_spans(TRACE, ROOT, START, STAGES)
    assert [s["spanId"] for s in first] == [s["spanId"] for s in again]
    assert len({s["spanId"] for s in first}) == len(first)
    assert all(len(s["spanId"]) == 16 for s in first)


def test_publish_sends_spans_and_extends_the_root_end(tmp_path: Path) -> None:
    h = _Harness(tmp_path, [_found()])
    h.publisher.publish(START, STAGES)
    assert len(h.posts) == 1
    url, headers, body = h.posts[0]
    assert url == "http://lf.test:3100/api/public/otel/v1/traces"
    assert headers["Authorization"].startswith("Basic ")
    spans = body["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert len(spans) == 4
    select = h.queries[0]
    assert ROOT_SPAN_NAME in select and "1800000000480" in select and "1800000000520" in select
    mutations = [q for q in h.queries if q.startswith("ALTER")]
    assert len(mutations) == 2
    assert all("1800000004250000" in q and f"'{TRACE}'" in q and f"'{ROOT}'" in q and "'proj1'" in q for q in mutations)
    assert {("events_core" in q, "events_full" in q) for q in mutations} == {(True, False), (False, True)}


def test_root_that_already_ends_later_is_left_alone(tmp_path: Path) -> None:
    h = _Harness(tmp_path, [_found(end_micro=1_800_000_009_000_000)])
    h.publisher.publish(START, STAGES)
    assert len(h.posts) == 1
    assert not [q for q in h.queries if q.startswith("ALTER")]


def test_polls_until_the_root_is_ingested(tmp_path: Path) -> None:
    h = _Harness(tmp_path, ["", "", _found()])
    h.publisher.publish(START, STAGES)
    assert h.sleeps == [2, 2]
    assert len(h.posts) == 1


def test_gives_up_quietly_when_the_root_never_shows(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    h = _Harness(tmp_path, [])
    h.publisher.publish(START, STAGES)
    assert not h.posts
    assert not [q for q in h.queries if q.startswith("ALTER")]
    assert sum(h.sleeps) >= 10


def test_disabled_publisher_does_nothing(tmp_path: Path) -> None:
    h = _Harness(tmp_path, [_found()])
    h.publisher._enabled = False
    h.publisher.publish(START, STAGES)
    assert not h.queries and not h.posts


def test_every_failure_is_swallowed(tmp_path: Path) -> None:
    def boom(*args, **kwargs):
        raise OSError("down")

    publisher = StageSpanPublisher(
        enabled=True,
        env_file=str(_env_file(tmp_path)),
        query_command=("ch", "-q"),
        run=boom,
        http_post=boom,
        sleep=lambda s: None,
        spawn=lambda fn: fn(),
    )
    publisher.publish(START, STAGES)

    h = _Harness(tmp_path, [_found()])
    h.publisher._http_post = boom
    h.publisher.publish(START, STAGES)


def test_missing_credentials_send_nothing(tmp_path: Path) -> None:
    h = _Harness(tmp_path, [_found()])
    h.publisher._env_file = str(tmp_path / "absent.env")
    h.publisher.publish(START, STAGES)
    assert not h.posts


def test_spawn_default_runs_off_the_calling_thread(tmp_path: Path) -> None:
    import threading

    seen: list[int] = []
    done = threading.Event()

    def run(args, **kwargs):
        seen.append(threading.get_ident())
        done.set()
        return subprocess.CompletedProcess(args, 0, "", "")

    publisher = StageSpanPublisher(
        enabled=True,
        env_file=str(_env_file(tmp_path)),
        query_command=("ch", "-q"),
        run=run,
        http_post=lambda *a: None,
        sleep=lambda s: None,
        find_timeout_sec=0,
    )
    publisher.publish(START, STAGES)
    assert done.wait(5)
    assert seen[0] != threading.get_ident()


def test_payload_is_json_serialisable(tmp_path: Path) -> None:
    h = _Harness(tmp_path, [_found()])
    h.publisher.publish(START, STAGES)
    json.dumps(h.posts[0][2])
