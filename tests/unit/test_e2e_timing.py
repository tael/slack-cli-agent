"""The e2e_sec audit item: Slack message to audit row in consecutive intervals."""

from __future__ import annotations

from dataclasses import replace

import pytest
from test_worker import FakeHandler, ctx, make_worker

from slack_cli_agent.core.context import AUTO_RESUME_KEY, WATCH_FOLLOWUP_KEY, RequestContext
from slack_cli_agent.core.ingress import IngressService
from slack_cli_agent.core.ports import HandleOutcome
from slack_cli_agent.observability.e2e_timing import INTERVAL_KEYS, e2e_audit, pickup_wait_sec
from slack_cli_agent.observability.stage_marks import StageMarks


def _ctx(
    *, ts: str = "1000.0", received_at: float | None = None, enqueued_at: float | None = None,
    claimed_at: float | None = None,
) -> RequestContext:
    return RequestContext(
        channel="D1", user="U1", ts=ts, thread_ts=ts, text="hi",
        received_at=received_at, enqueued_at=enqueued_at, claimed_at=claimed_at,
    )


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _stages(clock: _Clock, steps: list[tuple[str, float]]) -> StageMarks:
    marks = StageMarks(clock, 0.0)
    for name, sec in steps:
        clock.now += sec
        marks.mark(name)
    return marks


class TestStageMarksAfter:
    def test_sums_only_stages_marked_after_the_named_one(self) -> None:
        clock = _Clock()
        marks = _stages(clock, [("prep", 1.0), ("engine", 5.0), ("finish_review", 0.5), ("post", 0.25)])
        assert marks.after("engine") == pytest.approx(0.75)

    def test_unknown_stage_is_zero(self) -> None:
        clock = _Clock()
        marks = _stages(clock, [("prep", 1.0)])
        assert marks.after("engine") == 0.0


class TestE2eAudit:
    def _complete(self) -> tuple[RequestContext, StageMarks]:
        clock = _Clock()
        marks = _stages(clock, [("prep", 1.0), ("engine", 5.0), ("post", 0.5), ("pre_record", 0.25)])
        ctx = _ctx(received_at=1001.0, enqueued_at=1001.5, claimed_at=1002.0)
        return ctx, marks

    def test_intervals_add_up_to_total_with_zero_residual(self) -> None:
        ctx, marks = self._complete()
        out = e2e_audit(ctx, marks, start=1002.5, elapsed=6.0, record_at=1009.25)
        assert out["slack_to_receive_sec"] == pytest.approx(1.0)
        assert out["receive_to_enqueue_sec"] == pytest.approx(0.5)
        assert out["enqueue_to_claim_sec"] == pytest.approx(0.5)
        assert out["claim_to_start_sec"] == pytest.approx(0.5)
        assert out["handler_sec"] == pytest.approx(6.0)
        assert out["post_engine_sec"] == pytest.approx(0.75)
        assert out["total_sec"] == pytest.approx(9.25)
        assert out["residual_sec"] == pytest.approx(0.0)

    def test_unaccounted_time_shows_as_residual(self) -> None:
        ctx, marks = self._complete()
        out = e2e_audit(ctx, marks, start=1002.5, elapsed=6.0, record_at=1010.25)
        assert out["residual_sec"] == pytest.approx(1.0)

    def test_missing_stamp_leaves_its_interval_and_the_residual_unknown(self) -> None:
        _, marks = self._complete()
        ctx = _ctx(claimed_at=1002.0)
        out = e2e_audit(ctx, marks, start=1002.5, elapsed=6.0, record_at=1009.25)
        assert out["slack_to_receive_sec"] is None
        assert out["receive_to_enqueue_sec"] is None
        assert out["claim_to_start_sec"] == pytest.approx(0.5)
        assert out["residual_sec"] is None

    def test_disabled_stage_marks_leave_post_engine_unknown(self) -> None:
        ctx, _ = self._complete()
        out = e2e_audit(ctx, StageMarks(), start=1002.5, elapsed=6.0, record_at=1009.25)
        assert out["post_engine_sec"] is None
        assert out["residual_sec"] is None

    def test_unparsable_message_ts_gives_all_unknown(self) -> None:
        ctx, marks = self._complete()
        out = e2e_audit(replace(ctx, ts="not-a-time"), marks, start=1.0, elapsed=1.0, record_at=2.0)
        assert all(out[key] is None for key in (*INTERVAL_KEYS, "total_sec", "residual_sec"))


class TestPickupWait:
    def test_is_start_minus_message_ts(self) -> None:
        assert pickup_wait_sec(_ctx(), 1003.0) == pytest.approx(3.0)

    def test_bad_ts_is_none(self) -> None:
        assert pickup_wait_sec(_ctx(ts="x"), 1003.0) is None

    @pytest.mark.parametrize("key", [AUTO_RESUME_KEY, WATCH_FOLLOWUP_KEY])
    def test_continuation_counts_from_enqueue_not_origin_ts(self, key: str) -> None:
        ctx = replace(_ctx(ts="1000.0", enqueued_at=1200.0), extra={key: {"n": 1}})
        assert pickup_wait_sec(ctx, 1203.0) == pytest.approx(3.0)

    def test_continuation_without_enqueue_stamp_is_none(self) -> None:
        ctx = replace(_ctx(ts="1000.0"), extra={AUTO_RESUME_KEY: {"n": 1}})
        assert pickup_wait_sec(ctx, 1203.0) is None


def test_context_json_round_trip_keeps_intake_stamps_and_reads_old_payloads() -> None:
    ctx = _ctx(received_at=1.0, enqueued_at=2.0, claimed_at=3.0)
    assert RequestContext.from_json(ctx.to_json()) == ctx
    old = ctx.to_json().replace('"received_at": 1.0, ', "")
    assert RequestContext.from_json(old).received_at is None


def test_ingress_stamps_receive_time_and_passes_a_dropped_event_through() -> None:
    assert IngressService._received(_ctx(), 7.5) == _ctx(received_at=7.5)
    assert IngressService._received(None, 7.5) is None


def test_worker_stamps_enqueue_and_claim_time_into_the_handler_context(database) -> None:
    handler = FakeHandler(outcome=HandleOutcome(ok=True))
    worker, queue, _client = make_worker(database=database, handler=handler, now=lambda: 1000.0)
    queue.enqueue(ctx("1.1"))

    worker.run_once()

    assert handler.received[0].enqueued_at == 1000.0
    assert handler.received[0].claimed_at == 1000.0
