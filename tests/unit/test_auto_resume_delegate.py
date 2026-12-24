"""auto_resume for a trusted delegate bot, and the notice a refused resume leaves in the thread."""

from __future__ import annotations

from typing import Any

import pytest
from pipeline_builders import fail_response
from test_auto_resume import NOW, TAG, audit, clock, jobs, make, queued_contexts, turn

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.core.auto_resume import CONTINUE_TEXT, UNFINISHED_TEXT, ResumeSignal, take_resume_signal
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


class TestUnfinishedAnswerWithoutTheTag:
    @pytest.mark.parametrize(
        "answer",
        [
            "진행 중임. PR 은 만들었고 머지 확인이 남음",
            "<@UPEER> **진행 중임. 18:45까지 끝낼 예정**\n\n- 구현 끝남",
            "아직 진행 중임. 2번은 시작 전",
            "#1 은 머지함\n\n**남은 일**\n- #2 커밋과 푸시",
        ],
    )
    def test_it_resumes_for_a_trusted_delegate(self, audit, jobs, clock, database, answer) -> None:
        plan = make(audit, jobs, clock).plan(trusted_bot_turn(), take_resume_signal(answer)[1], closing=False)
        assert plan.commit(posted=True, watching=False)
        (queued,) = queued_contexts(database)
        assert queued.text == UNFINISHED_TEXT and "(1/2)" in plan.notice

    @pytest.mark.parametrize(
        "answer",
        [
            "요청한 3건을 모두 끝냄. 남은 일 없음",
            "완료함. 다른 세션이 #3 을 진행 중임",
            "진행 중임. 결제 승인이 필요함\n[[ASK]]",
        ],
    )
    def test_a_finished_or_waiting_answer_does_not(self, audit, jobs, clock, database, answer) -> None:
        plan = make(audit, jobs, clock).plan(trusted_bot_turn(), take_resume_signal(answer)[1], closing=False)
        assert not plan.commit(posted=True, watching=False)
        assert queued_contexts(database) == [] and plan.notice == ""

    def test_a_registered_watch_follows_up_instead(self, audit, jobs, clock, database) -> None:
        signal = take_resume_signal("진행 중임. CI 대기")[1]
        plan = make(audit, jobs, clock).plan(trusted_bot_turn(), signal, closing=False, watch_tagged=True)
        assert not plan.commit(posted=True, watching=True)
        assert queued_contexts(database) == []

    def test_an_owner_turn_is_left_to_its_own_finish_checks(self, audit, jobs, clock, database) -> None:
        plan = make(audit, jobs, clock).plan(turn(), take_resume_signal("진행 중임. 2번 남음")[1], closing=False)
        assert not plan.commit(posted=True, watching=False)

    def test_it_stops_at_the_cap_with_a_notice(self, audit, jobs, clock, database) -> None:
        t = trusted_bot_turn(extra={AUTO_RESUME_KEY: {"n": 2, "origin_ts": "1.1", "origin_start": NOW - 10}})
        plan = make(audit, jobs, clock).plan(t, take_resume_signal("진행 중임. 2번 남음")[1], closing=False)
        assert not plan.commit(posted=True, watching=False)
        assert "모두 사용함" in plan.notice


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
