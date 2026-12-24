"""auto_resume for a trusted delegate bot, and the notice a refused resume leaves in the thread."""

from __future__ import annotations

from typing import Any

import pytest
from test_auto_resume import NOW, TAG, audit, clock, jobs, make, queued_contexts, turn
from test_pipeline import fail_response

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.core.auto_resume import CONTINUE_TEXT, ResumeSignal
from slack_cli_agent.core.context import AUTO_RESUME_KEY, WATCH_FOLLOWUP_KEY
from slack_cli_agent.engine.base import FailureDetail

__all__ = ["audit", "clock", "jobs"]


def trusted_bot_turn(**kwargs: Any) -> Any:
    base: dict[str, Any] = {
        "user": "UPEER", "trust": TrustLevel.GENERAL, "delegated": True, "standing": True,
        "from_bot": True, "bot_id": "BPEER",
    }
    return turn(**{**base, **kwargs})


class TestTrustedDelegateBot:
    def test_its_unfinished_work_resumes_as_the_same_sender(self, audit, jobs, clock, database) -> None:
        plan = make(audit, jobs, clock).plan(trusted_bot_turn(), TAG, closing=False)
        plan.commit(posted=True, watching=False)

        (queued,) = queued_contexts(database)
        assert (queued.user, queued.bot_id, queued.from_bot) == ("UPEER", "BPEER", True)
        assert queued.text == CONTINUE_TEXT and "(1/2)" in plan.notice

    def test_the_resumed_turn_can_resume_again_until_the_cap(self, audit, jobs, clock, database) -> None:
        auto = make(audit, jobs, clock)
        for n, queues in ((1, True), (2, False)):
            step = {"n": n, "origin_ts": "1.1", "origin_start": NOW - 10}
            t = trusted_bot_turn(extra={AUTO_RESUME_KEY: step})
            assert auto.can_continue(t.principal, t.ctx) is queues

    def test_a_timed_out_turn_resumes(self, audit, jobs, clock, database) -> None:
        response = fail_response("timeout", FailureDetail(timeout_sec=900))
        assert make(audit, jobs, clock).on_timeout(trusted_bot_turn(response=response), lambda _t: "ts").resumed
        assert [c.user for c in queued_contexts(database)] == ["UPEER"]


class TestRefusalNotice:
    @pytest.mark.parametrize(
        ("kwargs", "limits"),
        [
            ({"trust": TrustLevel.GENERAL, "delegated": True}, {}),
            ({}, {"daily_cap": 0}),
            ({}, {"budget_sec": -1}),
            ({"extra": {WATCH_FOLLOWUP_KEY: 1}}, {}),
        ],
    )
    def test_a_stop_nothing_picks_up_asks_for_a_new_request(self, audit, jobs, clock, kwargs, limits) -> None:
        plan = make(audit, jobs, clock, **limits).plan(turn(**kwargs), TAG, closing=False)
        assert "재요청 필요" in plan.with_notice("본문")

    @pytest.mark.parametrize(
        ("kwargs", "signal", "closing"),
        [
            ({"trust": TrustLevel.GENERAL}, TAG, False),
            ({}, ResumeSignal(continue_tag=True, asked=True), False),
            ({}, TAG, True),
        ],
    )
    def test_other_refusals_stay_silent(self, audit, jobs, clock, kwargs, signal, closing) -> None:
        plan = make(audit, jobs, clock).plan(turn(**kwargs), signal, closing=closing)
        assert plan.with_notice("본문") == "본문"
