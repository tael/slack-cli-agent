"""Turns that share a session run one at a time.

A DM message is a top-level message with its own ts, so the queue (which
serializes on thread_ts) lets two of them run at once, while both resume the
one channel-scope session. Two engine processes on one session mix the
transcript, its delta and the usage.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_support import swap


class _Probe:
    """Engine stand-in that records how many calls overlap."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running = 0
        self.peak = 0

    def invoke(self, request: Any) -> Any:
        with self._lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
        time.sleep(0.15)
        with self._lock:
            self.running -= 1
        return ok_response(session_id="엔진발급")


def _run_together(pipeline: Any, contexts: list[Any]) -> None:
    threads = [threading.Thread(target=pipeline.handle, args=(c,)) for c in contexts]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)


def test_two_dm_turns_on_one_session_do_not_overlap() -> None:
    pipeline, _ = build_pipeline(responses=[])
    probe = _Probe()
    swap(pipeline, invoker=probe)

    _run_together(pipeline, [
        make_ctx(channel="D1", ts="1700000001.000100", thread_ts="1700000001.000100"),
        make_ctx(channel="D1", ts="1700000002.000200", thread_ts="1700000002.000200"),
    ])

    assert probe.peak == 1


def test_turns_on_different_sessions_still_run_in_parallel() -> None:
    pipeline, _ = build_pipeline(responses=[])
    probe = _Probe()
    swap(pipeline, invoker=probe)

    _run_together(pipeline, [
        make_ctx(channel="D1", ts="1700000001.000100", thread_ts="1700000001.000100"),
        make_ctx(channel="D2", ts="1700000002.000200", thread_ts="1700000002.000200"),
    ])

    assert probe.peak == 2
