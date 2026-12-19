"""A turn the user stopped ends once: no retry, no failure notice, nothing posted, recorded as stopped."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from test_pipeline import build_pipeline, fail_response, make_ctx, ok_response

from slack_cli_agent.core.pipeline_finish import FinishOutcomeMixin
from slack_cli_agent.engine.base import EngineRequest, EngineResponse
from slack_cli_agent.engine.turn_cancel import TurnCancel, holding_cancel
from slack_cli_agent.slack.reactions import USER_STOPPED_REASON


def stop_during_first_call(deps: dict[str, Any], cancel: TurnCancel) -> None:
    runner = deps["runner"]
    original = runner.run

    def run(engine: Any, request: EngineRequest) -> EngineResponse:
        response = original(engine, request)
        cancel.cancel()
        return response

    runner.run = run


def test_a_killed_turn_is_not_retried_and_posts_nothing(tmp_path: Path) -> None:
    pipeline, deps = build_pipeline(
        responses=[fail_response("nonzero_exit"), ok_response(body="새 세션 답")], tmp_path=tmp_path,
    )
    cancel = TurnCancel()
    stop_during_first_call(deps, cancel)

    with holding_cancel(cancel):
        outcome = pipeline.handle(make_ctx())

    assert len(deps["runner"].calls) == 1
    assert deps["publisher"].posted == []
    assert outcome.ok is True and outcome.silent is True and outcome.resumed is False
    assert outcome.silent_reason == USER_STOPPED_REASON
    assert deps["audit"].records[0]["failure"] == USER_STOPPED_REASON


def test_a_stop_after_the_answer_was_ready_still_posts_nothing(tmp_path: Path) -> None:
    pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
    cancel = TurnCancel()
    stop_during_first_call(deps, cancel)

    with holding_cancel(cancel):
        outcome = pipeline.handle(make_ctx())

    assert deps["publisher"].posted == []
    assert outcome.silent_reason == USER_STOPPED_REASON


def test_a_turn_nobody_stopped_is_unchanged(tmp_path: Path) -> None:
    pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)

    with holding_cancel(TurnCancel()):
        outcome = pipeline.handle(make_ctx())

    assert outcome.silent is False
    assert len(deps["publisher"].posted) == 1


def test_a_stopped_turn_does_not_close_the_progress_display_as_failed() -> None:
    failed: Any = SimpleNamespace(response=SimpleNamespace(failure_reason="nonzero_exit"))
    cancel = TurnCancel()

    assert FinishOutcomeMixin._shows_failure(failed) is True
    with holding_cancel(cancel):
        cancel.cancel()
        assert FinishOutcomeMixin._shows_failure(failed) is False
