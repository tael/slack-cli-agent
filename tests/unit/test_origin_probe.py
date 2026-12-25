"""The question-survival check starts with post-processing, and the post reads its result when it is fresh."""

from __future__ import annotations

import threading
from typing import Any

from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_support import swap


class Liveness:
    def __init__(self, verdict: bool | None = True, *, gate: threading.Event | None = None) -> None:
        self.verdict = verdict
        self.gate = gate
        self.calls: list[str] = []

    def alive(self, channel: str, ts: str) -> bool | None:
        self.calls.append(threading.current_thread().name)
        if self.gate is not None:
            self.gate.wait(5.0)
        return self.verdict


class LateOnce:
    """A thread check that finds a later message once, which sends the turn into a second engine call."""

    def __init__(self, clock: list[float], jump: float) -> None:
        self.clock, self.jump, self.used = clock, jump, False

    def check(self, channel: str, thread_ts: str, ts: str, scope: str) -> tuple[str, tuple[str, ...]]:
        self.clock[0] += self.jump
        if self.used:
            return "", ()
        self.used = True
        return "추가 질문", ("1700000009.000100",)


def _run(tmp_path: Any, checker: Liveness, **kwargs: Any) -> tuple[Any, Any]:
    pipeline, parts = build_pipeline(
        responses=[ok_response("답"), ok_response("다시 쓴 답")], origin_alive=checker, tmp_path=tmp_path, **kwargs,
    )
    pipeline.handle(make_ctx())
    return pipeline, parts


def test_a_plain_turn_checks_once_and_on_a_probe_thread(tmp_path: Any) -> None:
    checker = Liveness(True)
    _, parts = _run(tmp_path, checker)
    assert len(checker.calls) == 1
    assert checker.calls[0] != threading.main_thread().name
    assert parts["publisher"].posted[-1]["text"] == "답"


def test_a_question_found_deleted_by_the_probe_withholds_the_post(tmp_path: Any) -> None:
    checker = Liveness(False)
    _, parts = _run(tmp_path, checker)
    assert parts["publisher"].posted == []
    assert len(checker.calls) == 1


def test_an_old_probe_is_not_trusted_and_the_check_runs_again_before_the_post(tmp_path: Any) -> None:
    clock = [100.0]
    checker = Liveness(True)
    pipeline, _ = build_pipeline(
        responses=[ok_response("답"), ok_response("다시 쓴 답")], origin_alive=checker, tmp_path=tmp_path,
        late_addendum=LateOnce(clock, 30.0),
    )
    swap(pipeline, monotonic=lambda: clock[0])
    pipeline.handle(make_ctx())
    assert len(checker.calls) == 2
    assert checker.calls[-1] == threading.main_thread().name


def test_a_synthetic_request_has_no_probe(tmp_path: Any) -> None:
    from slack_cli_agent.core.context import WATCH_FOLLOWUP_KEY

    checker = Liveness(None)
    pipeline, _ = build_pipeline(responses=[ok_response("답")], origin_alive=checker, tmp_path=tmp_path)
    pipeline.handle(make_ctx(extra={WATCH_FOLLOWUP_KEY: True}))
    assert checker.calls == []
