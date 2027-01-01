"""A new-session retry after a failed first attempt runs inside what the first attempt left of the limit."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from pipeline_builders import build_pipeline, fail_response, make_ctx, ok_response
from test_auto_resume import owner_ctx, pipeline_with

from slack_cli_agent.core.context import AUTO_RESUME_KEY
from slack_cli_agent.core.timeout_retry import RETRY_TOTAL_RATIO, retry_budget
from slack_cli_agent.engine.base import FailureDetail
from slack_cli_agent.observability.request_timing import RequestTiming

LIMIT = 900.0


def timed_out():
    base = fail_response("timeout", FailureDetail(timeout_sec=900))
    return dataclasses.replace(base, elapsed=LIMIT)


class TestRetryBudget:
    def test_a_quick_failure_keeps_the_whole_limit(self) -> None:
        assert retry_budget(LIMIT, 5.0) == LIMIT

    def test_a_timeout_leaves_only_the_extra_share(self) -> None:
        assert retry_budget(LIMIT, LIMIT) == pytest.approx(LIMIT * (RETRY_TOTAL_RATIO - 1))

    def test_too_little_left_skips_the_retry(self) -> None:
        assert retry_budget(LIMIT, LIMIT * RETRY_TOTAL_RATIO - 10) is None

    def test_a_small_limit_still_gets_a_proportional_retry(self) -> None:
        assert retry_budget(30.0, 30.0) == pytest.approx(7.5)


class TestPipelineRetry:
    def test_timeout_retry_is_capped_to_the_extra_share(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[timed_out(), ok_response("새 세션 답")], tmp_path=tmp_path)
        pipeline.handle(make_ctx())
        first, second = deps["runner"].calls
        assert first.timeout_sec is None
        assert second.timeout_sec == pytest.approx(LIMIT * (RETRY_TOTAL_RATIO - 1))

    def test_a_quick_failure_retry_keeps_the_full_limit(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[fail_response("nonzero_exit"), ok_response("새 세션 답")], tmp_path=tmp_path)
        pipeline.handle(make_ctx())
        assert deps["runner"].calls[1].timeout_sec == LIMIT

    def test_timeout_is_not_retried_when_auto_resume_takes_over(self, tmp_path, database) -> None:
        pipeline, deps, _ = pipeline_with("on", [timed_out(), timed_out()], tmp_path, database)
        outcome = pipeline.handle(owner_ctx())
        assert len(deps["runner"].calls) == 1
        assert outcome.resumed is True

    def test_timeout_is_retried_when_auto_resume_is_off_or_shadow(self, tmp_path, database) -> None:
        for mode in ("off", "shadow"):
            pipeline, deps, _ = pipeline_with(mode, [timed_out(), timed_out()], tmp_path, database)
            pipeline.handle(owner_ctx())
            assert len(deps["runner"].calls) == 2, mode

    def test_timeout_is_retried_when_the_chain_is_spent(self, tmp_path, database) -> None:
        pipeline, deps, _ = pipeline_with("on", [timed_out(), timed_out()], tmp_path, database)
        step = {"n": 2, "origin_ts": "1700000001.000100", "origin_start": 1.0}
        pipeline.handle(owner_ctx(ts="1700000002.800100", extra={AUTO_RESUME_KEY: step}))
        assert len(deps["runner"].calls) == 2


class FakeTiming:
    def __init__(self, transcript: bool) -> None:
        self._transcript = transcript

    def compute(self, **_: object) -> RequestTiming:
        return RequestTiming(elapsed_sec=1.0, transcript=self._transcript)


class TestSessionAfterAFailedTurn:
    @pytest.mark.parametrize("recorded", [False, True])
    def test_only_a_session_the_engine_recorded_is_resumed(self, tmp_path: Path, recorded: bool) -> None:
        pipeline, deps = build_pipeline(
            responses=[fail_response("nonzero_exit"), fail_response("nonzero_exit"), ok_response()],
            request_timing=FakeTiming(recorded), tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        pipeline.handle(make_ctx(ts="1700000009.000100", thread_ts=make_ctx().thread_ts))

        failed, following = deps["runner"].calls[1:]
        assert following.resume is recorded
        assert (following.session_id == failed.session_id) is recorded
