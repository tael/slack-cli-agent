"""Watch queue runner: how `WatchJobChecker` routes a due job's `run_check` response to done, abandon or recheck."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import NO_DETAIL, EngineResponse, FailureDetail
from slack_cli_agent.guard.watch import WATCH_DONE_TAG, WATCH_STILL_TAG, WATCH_SUPERSEDED_TAG
from slack_cli_agent.observability.audit import (
    WATCH_ABANDONED_KIND,
    WATCH_CHECKED_KIND,
    WATCH_FINISHED_KIND,
)
from slack_cli_agent.reliability.watchjobs import WatchJob, WatchJobQueue
from slack_cli_agent.reliability.watchresult import WatchOutcome
from slack_cli_agent.reliability.watchrunner import WatchJobChecker, watch_supersede_prompt
from slack_cli_agent.storage.database import Database


def response(
    *, ok: bool, body: str, failure_reason: str | None = None,
    failure_detail: FailureDetail = NO_DETAIL,
) -> EngineResponse:
    return EngineResponse(
        ok=ok, body=body, session_id=None, model_actual=None,
        elapsed=0.0, turns=None, usage=None, failure_reason=failure_reason,
        failure_detail=failure_detail,
    )


class clocked_queue(WatchJobQueue):
    """Keeps the clock in a dict attribute so tests can advance time without overriding a real attribute."""

    def __init__(self, database: Database) -> None:
        self.clock_time = {"값": 1000.0}
        super().__init__(database, now=lambda: self.clock_time["값"])


@pytest.fixture
def queue(database: Database) -> clocked_queue:
    return clocked_queue(database)


@dataclass
class fake_channel_config:
    rich: bool = False
    flat_reply: bool = False


class fake_channel_list:
    def __init__(self, configs: dict[str, fake_channel_config] | None = None) -> None:
        self._configs = configs or {}

    def get(self, channel_id: str) -> fake_channel_config | None:
        return self._configs.get(channel_id)


@dataclass
class fake_publish:
    failure: bool = False
    post_history: list[tuple[str, str, str, bool]] = field(default_factory=list)
    flat_details: list[bool] = field(default_factory=list)

    def post(
        self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False
    ) -> str | None:
        if self.failure:
            raise RuntimeError("발신 실패")
        self.post_history.append((channel, thread_ts, text, rich))
        self.flat_details.append(flat)
        return "999.9"


@dataclass
class fake_reaction:
    removal_details: list[tuple[str, str, str]] = field(default_factory=list)
    done_details: list[tuple[str, str]] = field(default_factory=list)
    failure_details: list[tuple[str, str]] = field(default_factory=list)

    def remove(self, channel: str, ts: str, name: str) -> None:
        self.removal_details.append((channel, ts, name))

    def mark_done(self, channel: str, ts: str) -> None:
        self.done_details.append((channel, ts))

    def mark_failed(self, channel: str, ts: str) -> None:
        self.failure_details.append((channel, ts))


def config(**overrides: Any) -> RuntimeSettings:
    return RuntimeSettings().override(overrides)


def records_and_responds(
    record: list[Any], response_value: EngineResponse
) -> Callable[[WatchJob, WatchOutcome], EngineResponse]:
    def run(job: WatchJob, outcome: WatchOutcome) -> EngineResponse:
        record.append(job)
        return response_value

    return run


def checker(*, queue, run_check, publish=None, channel_list=None, config_value=None, reaction=None, notify_owner=None,
        judge=None, audit=None, thread_activity=None, run_supersede_check=None):
    return WatchJobChecker(
        queue=queue,
        run_check=run_check,
        results=judge,
        publisher=publish or fake_publish(),
        channels=channel_list or fake_channel_list(),
        settings=config_value or config(),
        reactions=reaction,
        notify_owner=notify_owner,
        audit=audit,
        thread_activity=thread_activity,
        run_supersede_check=run_supersede_check,
        now=lambda: queue.clock_time["값"],
    )


@dataclass
class fake_thread_activity:
    """Minimal `ThreadActivityPort` stub with fixed replied-since and transcript answers."""

    restated: bool = True
    transcript: str = "본답변이 이미 결과를 말했습니다."
    received_args: list[tuple[str, str, float]] = field(default_factory=list)

    def replied_since(self, channel: str, thread_ts: str, since: float) -> bool:
        self.received_args.append((channel, thread_ts, since))
        return self.restated

    def transcript_since(self, channel: str, thread_ts: str, since: float) -> str:
        return self.transcript


class TestCompletionHandling:
    def test_done_tag_present_posts_and_marks_done_in_queue(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        publish = fake_publish()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            publish=publish,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == [("C1", "111.1", "배포됐습니다", True)]
        assert queue.due(now=99999.0, min_gap=0.0) == []
        assert queue.expired(now=99999.0, max_age=0.0) == []

    def test_done_tag_string_does_not_remain_in_posted_body(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"결과 문구\n{WATCH_DONE_TAG}"),
            publish=publish,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert WATCH_DONE_TAG not in publish.post_history[0][2]

    def test_on_done_cleans_up_into_single_done_marker(self, queue) -> None:
        """`_settle`, called by mark_done, already removes the watch marker, so this path must not remove it too."""
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        reaction = fake_reaction()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            reaction=reaction,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert reaction.removal_details == []
        assert reaction.done_details == [("C1", "222.2")]

    def test_blank_msg_ts_does_not_touch_the_reaction(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        reaction = fake_reaction()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            reaction=reaction,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert reaction.removal_details == []
        assert reaction.done_details == []

    def test_in_a_rich_channel_the_post_goes_out_as_rich(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            publish=publish, channel_list=fake_channel_list({"C1": fake_channel_config(rich=True)}),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history[0][3] is True

    def test_flat_channel_watch_report_goes_out_without_thread(self, queue) -> None:
        # flat_reply channels post the main reply at channel top level, so the watch report goes there too.
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            publish=publish, channel_list=fake_channel_list({"C1": fake_channel_config(flat_reply=True)}),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.flat_details == [True]

    def test_watch_report_goes_to_thread_in_general_channel(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            publish=publish, channel_list=fake_channel_list({"C1": fake_channel_config()}),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.flat_details == [False]

    def test_post_raising_exception_still_marks_done(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        publish = fake_publish(failure=True)
        reaction = fake_reaction()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            publish=publish, reaction=reaction,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert reaction.done_details == [("C1", "222.2")]
        assert queue.due(now=99999.0, min_gap=0.0) == []


class TestEmptyCompletionReport:
    """A done tag with an empty body posted nothing while the job was still marked done."""

    def test_posts_default_phrase_if_body_is_only_tags(self, queue) -> None:
        queue.enqueue("C1", "111.1", "민감할 수 있는 감시 조건")
        publish = fake_publish()
        c = checker(queue=queue, run_check=lambda job, outcome: response(ok=True, body=WATCH_DONE_TAG), publish=publish)
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert len(publish.post_history) == 1
        body = publish.post_history[0][2]
        assert body.strip()
        # A condition can carry content pulled from linked threads or files, so the fallback text omits it.
        assert "민감할 수 있는 감시 조건" not in body

    def test_whitespace_only_posts_with_default_phrase(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"  \n {WATCH_DONE_TAG}\n "),
            publish=publish,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history[0][2].strip()

    def test_posts_as_is_if_body_present(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"끝났습니다 {WATCH_DONE_TAG}"),
            publish=publish,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history[0][2] == "끝났습니다"


class TestWhenBothTagsPresent:
    """When both tags arrive the done tag wins, and neither internal tag may remain in the posted body."""

    def test_a_body_with_both_tags_erased_gets_posted(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"{WATCH_STILL_TAG} 끝났습니다 {WATCH_DONE_TAG}"),
            publish=publish,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        body = publish.post_history[0][2]
        assert WATCH_DONE_TAG not in body
        assert WATCH_STILL_TAG not in body
        assert "끝났습니다" in body

    def test_it_records_that_the_response_is_contradictory(self, queue, caplog) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"{WATCH_STILL_TAG}{WATCH_DONE_TAG}"),
        )
        queue.clock_time["값"] = 2000.0
        with caplog.at_level(logging.WARNING):
            c.check_once()
        record = [r.getMessage() for r in caplog.records]
        assert any("태그" in m and "모순" in m for m in record)
        # Warn only: falling back to pending would leave the watch never finishing.
        assert queue.due(3000.0, 0.0) == []
        assert any("작업 1" in m and "확인 0회" in m for m in record)
        assert not any("배포 확인" in m for m in record)

    def test_done_tag_only_leaves_no_record(self, queue, caplog) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        c = checker(queue=queue, run_check=lambda job, outcome: response(ok=True, body=f"끝 {WATCH_DONE_TAG}"))
        queue.clock_time["값"] = 2000.0
        with caplog.at_level(logging.WARNING):
            c.check_once()
        assert caplog.records == []


class TestIncompleteHandling:
    def test_unfinished_does_not_post_and_only_updates_check_count(self, queue) -> None:
        job_id = queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body=f"아직 {WATCH_STILL_TAG}"),
            publish=publish,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == []
        remaining = queue.due(now=99999.0, min_gap=0.0)
        assert len(remaining) == 1
        assert remaining[0].id == job_id
        assert remaining[0].checks == 1

    def test_check_count_updated_without_exception_even_if_engine_response_fails(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        c = checker(queue=queue, run_check=lambda job, outcome: response(ok=False, body=""))
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert queue.due(now=99999.0, min_gap=0.0)[0].checks == 1

    def test_run_check_exception_does_not_stop_the_following_items_check(self, queue) -> None:
        queue.enqueue("C1", "111.1", "실패할 건")
        queue.enqueue("C1", "111.2", "정상 확인될 건")

        def run_check(job: WatchJob, outcome: Any) -> EngineResponse:
            if job.condition == "실패할 건":
                raise RuntimeError("엔진 오류")
            return response(ok=True, body=f"아직 {WATCH_STILL_TAG}")

        c = checker(queue=queue, run_check=run_check)
        queue.clock_time["값"] = 2000.0
        c.check_once()

        remaining = {due_job.condition: due_job.checks for due_job in queue.due(now=99999.0, min_gap=0.0)}
        assert remaining == {"실패할 건": 1, "정상 확인될 건": 1}


class TestPostFailureRecord:
    def test_done_report_send_failure_leaves_job_identifier(self, queue, caplog) -> None:
        """Without the job id the log cannot say which watch failed; the condition itself stays out of it."""
        queue.enqueue("C1", "111.1", "민감할 수 있는 감시 조건")
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"끝 {WATCH_DONE_TAG}"),
            publish=fake_publish(failure=True),
        )
        queue.clock_time["값"] = 2000.0
        with caplog.at_level(logging.ERROR):
            c.check_once()
        record = [r.getMessage() for r in caplog.records]
        assert any("작업 1" in m and "C1" in m for m in record)
        assert not any("민감할 수 있는 감시 조건" in m for m in record)


class TestCheckFailureDiagnosis:
    """Logs must tell an engine failure from a missing tag without carrying the response body or condition."""

    def test_engine_failure_records_cause_and_job_identifier(self, queue, caplog) -> None:
        job_id = queue.enqueue("C1", "111.1", "배포 확인")
        c = checker(queue=queue, run_check=lambda job, outcome: response(ok=False, body="", failure_reason="timeout"))
        queue.clock_time["값"] = 2000.0
        with caplog.at_level("WARNING"):
            c.check_once()

        record = "\n".join(r.getMessage() for r in caplog.records)
        assert "감시 확인 엔진 실패" in record
        assert "timeout" in record
        assert f"작업 {job_id}" in record
        assert queue.due(now=99999.0, min_gap=0.0)[0].checks == 1

    def test_engine_failure_also_records_diagnostic_values(self, queue, caplog) -> None:
        """The reason alone is not enough when the actual cause only shows up in the failure detail."""
        queue.enqueue("C1", "111.1", "배포 확인")
        c = checker(queue=queue, run_check=lambda job, outcome: response(
            ok=False, body="", failure_reason="nonzero_exit", failure_detail=FailureDetail(exit_code=137)))
        queue.clock_time["값"] = 2000.0
        with caplog.at_level("WARNING"):
            c.check_once()

        assert "exit_code=137" in "\n".join(r.getMessage() for r in caplog.records)

    def test_tag_omission_is_left_with_different_phrase_from_engine_failure(self, queue, caplog) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        c = checker(queue=queue, run_check=lambda job, outcome: response(ok=True, body="그냥 답했다"))
        queue.clock_time["값"] = 2000.0
        with caplog.at_level("WARNING"):
            c.check_once()

        record = "\n".join(r.getMessage() for r in caplog.records)
        assert "감시 확인 태그 누락" in record
        assert "감시 확인 엔진 실패" not in record

    def test_response_body_and_watch_condition_are_not_logged(self, queue, caplog) -> None:
        queue.enqueue("C1", "111.1", "xoxb-비밀토큰-조건")
        c = checker(queue=queue, run_check=lambda job, outcome: response(ok=True, body="xoxb-비밀토큰-본문"))
        queue.clock_time["값"] = 2000.0
        with caplog.at_level("WARNING"):
            c.check_once()

        record = "\n".join(r.getMessage() for r in caplog.records)
        assert "비밀토큰" not in record

    def test_response_body_is_not_logged_even_on_engine_failure_path(self, queue, caplog) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=False, body="xoxb-비밀토큰-본문", failure_reason="timeout"),
        )
        queue.clock_time["값"] = 2000.0
        with caplog.at_level("WARNING"):
            c.check_once()

        assert "비밀토큰" not in "\n".join(r.getMessage() for r in caplog.records)

    def test_no_warning_is_left_for_normal_completion_and_in_progress(self, queue, caplog) -> None:
        queue.enqueue("C1", "111.1", "끝난 건")
        queue.enqueue("C1", "111.2", "진행중인 건")

        def run_check(job: WatchJob, outcome: Any) -> EngineResponse:
            tag = WATCH_DONE_TAG if job.condition == "끝난 건" else WATCH_STILL_TAG
            return response(ok=True, body=f"보고 {tag}")

        c = checker(queue=queue, run_check=run_check, publish=fake_publish())
        queue.clock_time["값"] = 2000.0
        with caplog.at_level("WARNING"):
            c.check_once()

        assert [r.getMessage() for r in caplog.records] == []

    def test_run_check_exception_records_job_identifier_and_trace(self, queue, caplog) -> None:
        job_id = queue.enqueue("C1", "111.1", "터지는 건")

        def run_check(job: WatchJob, outcome: Any) -> EngineResponse:
            raise RuntimeError("엔진 오류")

        c = checker(queue=queue, run_check=run_check)
        queue.clock_time["값"] = 2000.0
        with caplog.at_level("ERROR"):
            c.check_once()

        assert any(f"작업 {job_id}" in r.getMessage() for r in caplog.records)
        assert any(r.exc_info is not None for r in caplog.records)


class TestGiveUpHandling:
    def test_giving_up_target_gets_owner_notification_and_is_marked_done(self, queue) -> None:
        queue.enqueue("C1", "111.1", "오래된 건")
        notice_details: list[str] = []
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"아직 {WATCH_STILL_TAG}"),
            notify_owner=notice_details.append,
            config_value=config(watch_job_max_age_sec=500.0),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert len(notice_details) == 1
        assert "오래된 건" in notice_details[0]
        assert queue.due(now=99999.0, min_gap=0.0) == []
        assert queue.expired(now=99999.0, max_age=0.0) == []

    def test_giving_up_target_is_marked_done_even_without_notify_owner(self, queue) -> None:
        queue.enqueue("C1", "111.1", "오래된 건")
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body=f"아직 {WATCH_STILL_TAG}"),
            config_value=config(watch_job_max_age_sec=500.0),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert queue.due(now=99999.0, min_gap=0.0) == []
        assert queue.expired(now=99999.0, max_age=0.0) == []

    def test_no_engine_call_for_items_given_up_in_same_round(self, queue) -> None:
        queue.enqueue("C1", "111.1", "오래된 건")
        invoked_times = {"값": 0}

        def run_check(job: WatchJob, outcome: Any) -> EngineResponse:
            invoked_times["값"] += 1
            return response(ok=True, body=f"아직 {WATCH_STILL_TAG}")

        c = checker(
            queue=queue, run_check=run_check,
            config_value=config(watch_job_max_age_sec=500.0, watch_job_min_gap_sec=0.0),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert invoked_times["값"] == 0


class pinned_judge:
    """Returns an outcome directly so a test needs no result file layout."""

    def __init__(self, outcome) -> None:
        self._outcome = outcome
        self.received_args: list[str] = []

    def read(self, run_id: str):
        self.received_args.append(run_id)
        return self._outcome


class TestCompletionDecidedByResultFile:
    """Completion comes from the result outcome, not only from the model attaching a done tag."""

    def _call_record(self):
        call: list[Any] = []

        def run_check(job, outcome):
            call.append((job, outcome))
            return response(ok=True, body="결과 문구")

        return call, run_check

    def test_when_in_progress_the_engine_is_not_called(self, queue) -> None:
        """One check is one engine call, and there is nothing to ask while the job still runs."""
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        queue.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        call, run_check = self._call_record()
        c = checker(queue=queue, run_check=run_check, judge=pinned_judge(WatchOutcome.RUNNING))
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert call == []
        # checks counts engine calls; counting skipped ones would burn the check limit on running jobs.
        assert [due_job.checks for due_job in queue.due(now=99999.0, min_gap=0.0)] == [0]

    def test_ended_in_success_is_done_even_without_tag(self, queue) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        queue.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        publish = fake_publish()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="배포됐습니다"),
            publish=publish, judge=pinned_judge(WatchOutcome.SUCCEEDED),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == [("C1", "111.1", "배포됐습니다", True)]
        assert queue.due(now=99999.0, min_gap=0.0) == []

    def test_done_even_when_it_ended_in_failure(self, queue) -> None:
        """Failure is terminal; rechecking would keep calling the engine up to the check limit."""
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        queue.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        publish = fake_publish()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="실패했습니다"),
            publish=publish, judge=pinned_judge(WatchOutcome.FAILED),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == [("C1", "111.1", "실패했습니다", True)]
        assert queue.due(now=99999.0, min_gap=0.0) == []

    def test_passes_verdict_result_to_confirm_turn(self, queue) -> None:
        """Success and failure report differently, so the check turn has to know which one it is."""
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        queue.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        call, run_check = self._call_record()
        c = checker(queue=queue, run_check=run_check, judge=pinned_judge(WatchOutcome.FAILED))
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert [result for _job, result in call] == [WatchOutcome.FAILED]

    def test_undeterminable_splits_by_tag_as_before(self, queue) -> None:
        """Jobs enqueued before this column existed have no result file to read."""
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="아직입니다 " + WATCH_STILL_TAG),
            publish=publish, judge=pinned_judge(WatchOutcome.UNKNOWN),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == []
        assert [due_job.checks for due_job in queue.due(now=99999.0, min_gap=0.0)] == [1]

    def test_without_a_judge_it_runs_as_before(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"끝 {WATCH_DONE_TAG}"),
            publish=publish,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == [("C1", "111.1", "끝", True)]


class TestTerminalStateTakesPrecedenceOverGiveUp:
    """Abandoning first would drop the completion report of a job that had already finished."""

    def test_a_finished_job_is_reported_even_after_the_expiry_clock_time(self, queue) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        queue.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        publish = fake_publish()
        notice: list[str] = []
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="배포됐습니다"),
            publish=publish, judge=pinned_judge(WatchOutcome.SUCCEEDED),
            config_value=config(watch_job_max_age_sec=10.0), notify_owner=notice.append,
        )
        queue.clock_time["값"] = 99999.0
        c.check_once()

        assert publish.post_history == [("C1", "111.1", "배포됐습니다", True)]
        assert notice == []

    def test_unfinished_item_is_given_up_as_before(self, queue) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        queue.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        notice: list[str] = []
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="무시"),
            judge=pinned_judge(WatchOutcome.RUNNING),
            config_value=config(watch_job_max_age_sec=10.0), notify_owner=notice.append,
        )
        queue.clock_time["값"] = 99999.0
        c.check_once()

        assert len(notice) == 1
        assert queue.due(now=99999.0, min_gap=0.0) == []


class TestDefaultReportForFailedItems:
    """An empty report falling back to "finished" would read like success."""

    def test_if_the_report_is_empty_it_writes_that_it_failed(self, queue) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        queue.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        publish = fake_publish()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="   "),
            publish=publish, judge=pinned_judge(WatchOutcome.FAILED),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        body = publish.post_history[0][2]
        assert "실패" in body


class TestJudgedByActualResultFile:
    """A stub reader would hide a swapped argument order between reader and checker, so use a real file."""

    def test_completes_without_a_tag_when_a_file_with_the_marker_stamped_exists(self, queue, tmp_path) -> None:
        from slack_cli_agent.reliability.watchresult import WatchResultReader

        result = tmp_path / ".watch-out"
        result.mkdir()
        (result / "r1.out").write_text("다 됐다\n__SCA_WATCH_EXIT__=0\n", encoding="utf-8")
        queue.enqueue("C1", "111.1", "배포 확인", workdir=str(tmp_path), run_id="r1")
        publish = fake_publish()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="배포됐습니다"),
            publish=publish, judge=WatchResultReader(result),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == [("C1", "111.1", "배포됐습니다", True)]

    def test_does_not_call_the_engine_when_there_is_no_marker(self, queue, tmp_path) -> None:
        from slack_cli_agent.reliability.watchresult import WatchResultReader

        result = tmp_path / ".watch-out"
        result.mkdir()
        (result / "r1.out").write_text("진행 중\n", encoding="utf-8")
        queue.enqueue("C1", "111.1", "배포 확인", workdir=str(tmp_path), run_id="r1")
        call: list[Any] = []
        c = checker(
            queue=queue,
            run_check=records_and_responds(call, response(ok=True, body="x")),
            judge=WatchResultReader(result),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert call == []


class TestMarkerOfGivenUpItems:
    """Abandon notifies only the owner, so a leftover watch marker would make the channel think it is still live."""

    def test_cleans_up_with_one_failure_marker(self, queue) -> None:
        """ReactionMarker.remove swallows Slack errors, so a separate removal can leave both markers on."""
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        reaction = fake_reaction()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="무시"),
            reaction=reaction, config_value=config(watch_job_max_age_sec=10.0),
            notify_owner=lambda body: None,
        )
        queue.clock_time["값"] = 99999.0
        c.check_once()

        assert reaction.removal_details == []
        assert reaction.failure_details == [("C1", "222.2")]
        assert reaction.done_details == []

    def test_does_nothing_when_the_marker_target_message_is_missing(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        reaction = fake_reaction()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="무시"),
            reaction=reaction, config_value=config(watch_job_max_age_sec=10.0),
            notify_owner=lambda body: None,
        )
        queue.clock_time["값"] = 99999.0
        c.check_once()

        assert reaction.removal_details == []
        assert reaction.failure_details == []

    def test_a_reaction_blowup_notifies_only_once(self, queue) -> None:
        """Closing the queue precedes marking; reversed, an exception skips the close and the abandon repeats."""
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")

        class raising_reaction(fake_reaction):
            def mark_failed(self, channel: str, ts: str) -> None:
                raise RuntimeError("리액션 실패")

        notice: list[str] = []
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="무시"),
            reaction=raising_reaction(), config_value=config(watch_job_max_age_sec=10.0),
            notify_owner=notice.append,
        )
        queue.clock_time["값"] = 99999.0
        c.check_once()
        c.check_once()

        assert len(notice) == 1
        assert queue.due(now=99999.0, min_gap=0.0) == []


class TestReactionFailureOnCompletionPath:
    """The queue must close even when marker cleanup raises, or the next round reposts the same report."""

    def test_report_goes_out_once_even_if_done_marker_blows_up(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")

        class raising_reaction(fake_reaction):
            def mark_done(self, channel: str, ts: str) -> None:
                raise RuntimeError("리액션 실패")

        publish = fake_publish()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            reaction=raising_reaction(), publish=publish,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()
        c.check_once()

        assert len(publish.post_history) == 1
        assert queue.due(now=99999.0, min_gap=0.0) == []


class TestQueueClosedFirst:
    """Order is pinned on its own: `except Exception` misses BaseException and cleanup may gain another call."""

    def _queue_state_at_marker_time(self, queue, *, giving_up: bool) -> list:
        record: list = []

        class peeking_reaction(fake_reaction):
            def mark_done(receiver, channel: str, ts: str) -> None:
                record.append(queue.due(now=99999.0, min_gap=0.0))
                super().mark_done(channel, ts)

            def mark_failed(receiver, channel: str, ts: str) -> None:
                record.append(queue.due(now=99999.0, min_gap=0.0))
                super().mark_failed(channel, ts)

        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            reaction=peeking_reaction(),
            config_value=config(watch_job_max_age_sec=10.0) if giving_up else None,
            notify_owner=(lambda body: None) if giving_up else None,
        )
        queue.clock_time["값"] = 99999.0 if giving_up else 2000.0
        c.check_once()
        return record

    def test_done_path_has_queue_closed_before_marker(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        assert self._queue_state_at_marker_time(queue, giving_up=False) == [[]]

    def test_giving_up_path_has_the_queue_closed_before_the_marker(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        assert self._queue_state_at_marker_time(queue, giving_up=True) == [[]]


class fake_audit:
    def __init__(self) -> None:
        self.audit_records: list[tuple[str, dict[str, Any]]] = []

    def record(self, kind: str, *, channel: str = "", thread_ts: str = "", **fields: Any) -> None:
        self.audit_records.append((kind, {"channel": channel, "thread_ts": thread_ts, **fields}))


class raising_audit:
    def record(self, kind: str, *, channel: str = "", thread_ts: str = "", **fields: Any) -> None:
        raise RuntimeError("기록 실패")


class TestWatchRunRecord:
    """checks and last_run are state only, so a run left no trace; the condition and body stay out of the record."""

    def test_one_confirmation_round_remains(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        audit = fake_audit()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"아직입니다 {WATCH_STILL_TAG}"),
            audit=audit,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        category = [kind for kind, _ in audit.audit_records]
        assert WATCH_CHECKED_KIND in category
        record = dict(audit.audit_records)[WATCH_CHECKED_KIND]
        assert record["watch_job_id"] == 1
        assert record["ok"] is True
        assert record["channel"] == "C1"

    def test_record_does_not_hold_condition_and_body(self, queue) -> None:
        queue.enqueue("C1", "111.1", "비밀조건입니다", msg_ts="222.2")
        audit = fake_audit()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"비밀본문입니다 {WATCH_STILL_TAG}"),
            audit=audit,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        written_item = str(audit.audit_records)
        assert "비밀조건입니다" not in written_item
        assert "비밀본문입니다" not in written_item

    def test_done_remains_as_separate_category(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        audit = fake_audit()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            audit=audit,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert WATCH_FINISHED_KIND in [kind for kind, _ in audit.audit_records]

    def test_giving_up_remains_as_a_separate_category(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        audit = fake_audit()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="안 불린다"),
            config_value=config(watch_job_max_age_sec=10.0), audit=audit,
        )
        queue.clock_time["값"] = 9999.0
        c.check_once()

        record = dict(audit.audit_records)
        assert WATCH_ABANDONED_KIND in record
        assert record[WATCH_ABANDONED_KIND]["watch_job_id"] == 1

    def test_engine_exception_keeps_only_category_not_message(self, queue) -> None:
        def raises(job, outcome):
            raise RuntimeError("비밀예외메시지")

        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        audit = fake_audit()
        c = checker(queue=queue, run_check=raises, audit=audit)
        queue.clock_time["값"] = 2000.0
        c.check_once()

        record = dict(audit.audit_records)[WATCH_CHECKED_KIND]
        assert record["exception_type"] == "RuntimeError"
        assert "비밀예외메시지" not in str(audit.audit_records)
        assert record["ok"] is False

    def test_watch_keeps_running_even_if_recording_fails(self, queue) -> None:
        """An already finished watch must not be lost because the audit write failed."""
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        publish = fake_publish()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            publish=publish, audit=raising_audit(),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history
        assert queue.due(3000.0, 0.0) == []

    def test_without_audit_it_runs_as_is(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        publish = fake_publish()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            publish=publish,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history


class TestReportResend:
    """Job completion and report delivery are separate; one marker for both loses the report when sending fails."""

    def test_if_the_send_fails_it_leaves_a_report(self, queue: clocked_queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포 끝났다 {WATCH_DONE_TAG}"),
            publish=fake_publish(failure=True),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        remaining_report = queue.pending_reports()
        assert [(r.channel, r.thread_ts) for r in remaining_report] == [("C1", "111.1")]
        assert "배포 끝났다" in remaining_report[0].body

    def test_resends_only_that_report_in_the_next_round(self, queue: clocked_queue) -> None:
        """No second engine call: the check is already done and only delivery is left."""
        queue.enqueue("C1", "111.1", "배포 확인")
        call: list[Any] = []
        publish = fake_publish(failure=True)
        c = checker(
            queue=queue,
            run_check=records_and_responds(call, response(ok=True, body=f"배포 끝났다 {WATCH_DONE_TAG}")),
            publish=publish,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()
        assert len(call) == 1

        publish.failure = False
        queue.clock_time["값"] = 3000.0
        c.check_once()

        assert len(call) == 1
        assert [(post[0], post[1]) for post in publish.post_history] == [("C1", "111.1")]
        assert "배포 끝났다" in publish.post_history[0][2]

    def test_once_sent_it_is_not_sent_again(self, queue: clocked_queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish(failure=True)
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포 끝났다 {WATCH_DONE_TAG}"),
            publish=publish,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()
        publish.failure = False
        queue.clock_time["값"] = 3000.0
        c.check_once()
        queue.clock_time["값"] = 4000.0
        c.check_once()

        assert len(publish.post_history) == 1
        assert queue.pending_reports() == []

    def test_remains_as_is_if_resend_also_fails(self, queue: clocked_queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포 끝났다 {WATCH_DONE_TAG}"),
            publish=fake_publish(failure=True),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()
        queue.clock_time["값"] = 3000.0
        c.check_once()

        assert len(queue.pending_reports()) == 1

    def test_on_send_success_it_does_not_leave_a_record(self, queue: clocked_queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포 끝났다 {WATCH_DONE_TAG}"),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert queue.pending_reports() == []

    def test_channel_rich_config_is_used_as_is_on_resend_too(self, queue: clocked_queue) -> None:
        """A plain-text resend would make the same report look different between rounds."""
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish(failure=True)
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포 끝났다 {WATCH_DONE_TAG}"),
            publish=publish, channel_list=fake_channel_list({"C1": fake_channel_config(rich=True)}),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()
        publish.failure = False
        queue.clock_time["값"] = 3000.0
        c.check_once()

        assert publish.post_history[0][3] is True


class TestUnlaunchedWatchRunsCheck:
    """RUNNING skips the engine call, but a condition watch with no background job must still be checked."""

    def test_not_launched_runs_engine_confirmation(self, queue) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        queue.enqueue("C1", "111.1", "커밋이 생겼는지 본다", workdir="/w", run_id="r1")
        call: list[tuple[object, object]] = []

        def run_check(job, outcome):
            call.append((job.id, outcome))
            return response(ok=True, body="아직입니다")

        c = checker(queue=queue, run_check=run_check, judge=pinned_judge(WatchOutcome.NOT_LAUNCHED))
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert [result for _job, result in call] == [WatchOutcome.NOT_LAUNCHED]
        assert [due_job.checks for due_job in queue.due(now=99999.0, min_gap=0.0)] == [1]


class TestSetsCheckCountLimit:
    """check_once did not pass max_checks to due and expired, so a watch kept calling the engine unbounded."""

    def test_asks_no_more_once_upper_bound_reached(self, queue) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        queue.enqueue("C1", "111.1", "커밋 확인", workdir="/w", run_id="r1")
        call: list[object] = []

        def run_check(job, outcome):
            call.append(job.id)
            return response(ok=True, body="아직")

        c = checker(
            queue=queue,
            run_check=run_check,
            judge=pinned_judge(WatchOutcome.NOT_LAUNCHED),
            config_value=config(watch_job_max_checks=2, watch_job_max_age_sec=99999.0),
            notify_owner=lambda _text: None,
        )
        for round_number in range(4):
            queue.clock_time["값"] = 2000.0 + round_number * 1000
            c.check_once()

        assert len(call) == 2

    def test_item_at_upper_bound_gives_giving_up_report(self, queue) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        queue.enqueue("C1", "111.1", "커밋 확인", workdir="/w", run_id="r1")
        notice: list[str] = []
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="아직"),
            judge=pinned_judge(WatchOutcome.NOT_LAUNCHED),
            config_value=config(watch_job_max_checks=1, watch_job_max_age_sec=99999.0),
            notify_owner=notice.append,
        )
        for round_number in range(3):
            queue.clock_time["값"] = 2000.0 + round_number * 1000
            c.check_once()

        assert len(notice) == 1
        assert queue.due(now=99999.0, min_gap=0.0) == []


class TestFinishedWorkAfterHittingLimitAlsoReported:
    """Capping only in due drops the report of a job already finished and leaves it open in the queue forever."""

    def test_in_the_terminal_state_a_done_report_is_made_even_at_the_upper_bound(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        publish = fake_publish()
        notice: list[str] = []
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body="끝났습니다"),
            publish=publish,
            judge=pinned_judge(WatchOutcome.SUCCEEDED),
            config_value=config(watch_job_max_checks=0, watch_job_max_age_sec=99999.0),
            notify_owner=notice.append,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == [("C1", "111.1", "끝났습니다", True)]
        assert notice == []
        assert queue.expired(now=99999.0, max_age=0.0) == []

    def test_confirmation_does_not_run_twice_in_same_round(self, queue) -> None:
        """A job checked in the expired pass must be marked handled, or due calls the engine again this round."""
        queue.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        call: list[int] = []

        def run_check(job, outcome):
            call.append(job.id)
            return response(ok=False, body="", failure_reason="보고 생성 실패")

        c = checker(
            queue=queue,
            run_check=run_check,
            judge=pinned_judge(WatchOutcome.SUCCEEDED),
            config_value=config(watch_job_max_checks=0, watch_job_max_age_sec=99999.0),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert len(call) == 1


class TestDistinguishesGiveUpReasons:
    """expired returns age and count overruns in one list, so without a reason a count stop reads as a timeout."""

    def test_reports_the_count_upper_bound_that_way(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        notice: list[str] = []
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body="아직"),
            judge=pinned_judge(WatchOutcome.NOT_LAUNCHED),
            config_value=config(watch_job_max_checks=1, watch_job_max_age_sec=99999.0),
            notify_owner=notice.append,
        )
        for round_number in range(3):
            queue.clock_time["값"] = 2000.0 + round_number * 1000
            c.check_once()

        assert len(notice) == 1
        assert "하루" not in notice[0]
        assert "확인 횟수 상한" in notice[0]

    def test_time_upper_bound_is_reported_as_actual_elapsed(self, queue) -> None:
        """The limit is configurable, so a hard-coded "a day" would be false under other settings."""
        queue.enqueue("C1", "111.1", "배포 확인")
        notice: list[str] = []
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="안 불린다"),
            config_value=config(watch_job_max_age_sec=10.0), notify_owner=notice.append,
        )
        queue.clock_time["값"] = 1000.0 + 2 * 3600
        c.check_once()

        assert len(notice) == 1
        assert "2시간 넘게 못 끝낸" in notice[0]

    def test_default_upper_bound_phrase_means_same_as_source(self, queue) -> None:
        """At the default limit the elapsed text has to mean the same as the original "over a day"."""
        queue.enqueue("C1", "111.1", "배포 확인")
        notice: list[str] = []
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="안 불린다"),
            config_value=config(watch_job_max_checks=99999), notify_owner=notice.append,
        )
        queue.clock_time["값"] = 1000.0 + 25 * 3600
        c.check_once()

        assert "25시간 넘게 못 끝낸" in notice[0]

    def test_count_is_the_reason_if_upper_bound_is_0(self, queue) -> None:
        """A limit of 0 runs no check at all, so reporting a timeout would name the wrong limit."""
        queue.enqueue("C1", "111.1", "배포 확인")
        notice: list[str] = []
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="안 불린다"),
            config_value=config(watch_job_max_checks=0, watch_job_max_age_sec=99999.0),
            notify_owner=notice.append,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert len(notice) == 1
        assert "확인 횟수 상한" in notice[0]

    def test_if_both_were_passed_it_writes_the_count(self, queue) -> None:
        """A policy choice: the record cannot tell which limit was hit first."""
        queue.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        notice: list[str] = []
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body="아직"),
            judge=pinned_judge(WatchOutcome.NOT_LAUNCHED),
            config_value=config(watch_job_max_checks=1, watch_job_max_age_sec=1500.0),
            notify_owner=notice.append,
        )
        for round_number in range(3):
            queue.clock_time["값"] = 2000.0 + round_number * 1000
            c.check_once()

        assert "확인 횟수 상한" in notice[0]

    def test_audit_record_keeps_the_reason(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        audit = fake_audit()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body="아직"),
            judge=pinned_judge(WatchOutcome.NOT_LAUNCHED),
            config_value=config(watch_job_max_checks=1, watch_job_max_age_sec=99999.0),
            audit=audit,
        )
        for round_number in range(3):
            queue.clock_time["값"] = 2000.0 + round_number * 1000
            c.check_once()

        record = dict(audit.audit_records)
        assert record[WATCH_ABANDONED_KIND]["reason"] == "max_checks"

    def test_timeout_record_also_keeps_reason(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        audit = fake_audit()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body="안 불린다"),
            config_value=config(watch_job_max_age_sec=10.0), audit=audit,
        )
        queue.clock_time["값"] = 9999.0
        c.check_once()

        assert dict(audit.audit_records)[WATCH_ABANDONED_KIND]["reason"] == "max_age"

    @pytest.mark.parametrize(
        "elapsed, expected",
        [(90000.0, "25시간"), (5400.0, "1시간"), (600.0, "10분"), (30.0, "30초")],
    )
    def test_elapsed_is_read_with_changed_unit(self, elapsed: float, expected: str) -> None:
        from slack_cli_agent.reliability.watchrunner import _elapsed_text

        assert _elapsed_text(elapsed) == expected


class TestWatchRecordModelColumn:
    """The actual model was written into the asked-model field, leaving the model column empty."""

    def _record(self, queue, response_value):
        audit = fake_audit()
        c = checker(queue=queue, run_check=lambda job, outcome: response_value, audit=audit)
        queue.clock_time["값"] = 2000.0
        c.check_once()
        return dict(audit.audit_records)[WATCH_CHECKED_KIND]

    def test_requested_model_goes_into_model_column(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        response_value = response(ok=True, body=f"아직입니다 {WATCH_STILL_TAG}")
        record = self._record(queue, replace(response_value, model_asked="gpt-5.6-luna"))
        assert record["model"] == "gpt-5.6-luna"

    def test_actually_run_model_goes_in_separately(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        response_value = response(ok=True, body=f"아직입니다 {WATCH_STILL_TAG}")
        record = self._record(
            queue, replace(response_value, model_asked="claude-opus-5", model_actual="claude-haiku-4-5"),
        )
        assert record["model"] == "claude-opus-5"
        assert record["model_actual"] == "claude-haiku-4-5"

    def test_if_unknown_the_actual_column_is_not_put_in(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        response_value = response(ok=True, body=f"아직입니다 {WATCH_STILL_TAG}")
        record = self._record(queue, replace(response_value, model_asked="claude-opus-5"))
        assert "model_actual" not in record


class TestWatchSupersedePrompt:
    def test_description_carries_every_transcript_draft(self) -> None:
        prompt = watch_supersede_prompt("배포 확인", "대화 내용", "완료 보고 초안")
        assert "배포 확인" in prompt
        assert "대화 내용" in prompt
        assert "완료 보고 초안" in prompt
        assert WATCH_SUPERSEDED_TAG in prompt
        assert WATCH_DONE_TAG in prompt

    def test_names_no_particular_bot(self) -> None:
        assert "마메치" not in watch_supersede_prompt("배포 확인", "대화 내용", "완료 보고 초안")


class TestJustBeforeSendDuplicateVerdict:
    """Right before posting, `_finish` rechecks whether the main reply already said the same result."""

    def test_does_not_post_report_if_main_answer_already_said(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        publish = fake_publish()
        thread_activity = fake_thread_activity(restated=True)
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            publish=publish,
            thread_activity=thread_activity,
            run_supersede_check=lambda job, transcript, draft: response(
                ok=True, body=WATCH_SUPERSEDED_TAG,
            ),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == []
        assert queue.due(now=99999.0, min_gap=0.0) == []
        assert queue.expired(now=99999.0, max_age=0.0) == []

    def test_posts_as_usual_if_main_answer_never_said(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        thread_activity = fake_thread_activity(restated=False)
        invoked_verdict = {"값": False}

        def run_supersede_check(job, transcript, draft):
            invoked_verdict["값"] = True
            return response(ok=True, body=WATCH_SUPERSEDED_TAG)

        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            publish=publish, thread_activity=thread_activity, run_supersede_check=run_supersede_check,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == [("C1", "111.1", "배포됐습니다", True)]
        # No recheck runs at all: with no main reply there is nothing to compare against.
        assert invoked_verdict["값"] is False

    def test_a_done_verdict_on_recheck_posts_as_usual(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            publish=publish, thread_activity=fake_thread_activity(restated=True),
            run_supersede_check=lambda job, transcript, draft: response(ok=True, body=WATCH_DONE_TAG),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == [("C1", "111.1", "배포됐습니다", True)]

    def test_the_report_goes_out_even_if_the_recheck_call_fails(self, queue) -> None:
        """Losing the recheck is better than losing the report over a rare duplicate."""
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()

        def raising_recheck(job, transcript, draft):
            raise RuntimeError("재확인 엔진 오류")

        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            publish=publish, thread_activity=fake_thread_activity(restated=True),
            run_supersede_check=raising_recheck,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == [("C1", "111.1", "배포됐습니다", True)]

    def test_the_report_goes_out_even_if_the_recheck_engine_response_fails(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            publish=publish, thread_activity=fake_thread_activity(restated=True),
            run_supersede_check=lambda job, transcript, draft: response(ok=False, body=""),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == [("C1", "111.1", "배포됐습니다", True)]

    def test_no_collaborator_runs_as_usual_without_reconfirmation(self, queue) -> None:
        """Missing either thread_activity or run_supersede_check skips the whole recheck."""
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = fake_publish()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            publish=publish,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == [("C1", "111.1", "배포됐습니다", True)]

    def test_replaced_item_is_also_marked_done_and_marker_cleaned_up(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        reaction = fake_reaction()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            reaction=reaction, thread_activity=fake_thread_activity(restated=True),
            run_supersede_check=lambda job, transcript, draft: response(
                ok=True, body=WATCH_SUPERSEDED_TAG,
            ),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert reaction.done_details == [("C1", "222.2")]
        assert queue.due(now=99999.0, min_gap=0.0) == []

    def test_replacement_is_left_in_audit_as_superseded(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        audit = fake_audit()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            audit=audit, thread_activity=fake_thread_activity(restated=True),
            run_supersede_check=lambda job, transcript, draft: response(
                ok=True, body=WATCH_SUPERSEDED_TAG,
            ),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        record = dict(audit.audit_records)
        assert record[WATCH_FINISHED_KIND]["superseded"] is True

    def test_after_registration_the_transcript_is_passed_to_the_reconfirmation_prompt(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        thread_activity = fake_thread_activity(restated=True, transcript="등록 뒤 오간 말")
        received_transcript = []

        def run_supersede_check(job, transcript, draft):
            received_transcript.append(transcript)
            return response(ok=True, body=WATCH_DONE_TAG)

        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            thread_activity=thread_activity, run_supersede_check=run_supersede_check,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert received_transcript == ["등록 뒤 오간 말"]

    def test_recheck_also_applies_to_path_ended_by_result_file(self, queue) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome

        queue.enqueue("C1", "111.1", "배포 확인", workdir="/w", run_id="r1")
        publish = fake_publish()
        pinned_judge_value = pinned_judge(WatchOutcome.SUCCEEDED)
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body="배포됐습니다"),
            publish=publish, judge=pinned_judge_value,
            thread_activity=fake_thread_activity(restated=True),
            run_supersede_check=lambda job, transcript, draft: response(
                ok=True, body=WATCH_SUPERSEDED_TAG,
            ),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.post_history == []


class TestSameThreadWatchCompletionContract:
    """An earlier watch covering only part of a thread's conditions finished alone and reported completion."""

    condition_25 = "구치파치 재기동 확인 : bot.pid 값 변경, apply-request 소멸, claude_account example.user"
    condition_26 = "이전 worker 34667, 42173 종료를 ps 로 확인"

    def test_a_condition_watch_registered_later_inherits_the_earlier_condition(self, queue: clocked_queue) -> None:
        first_item = queue.enqueue("C1", "100.1", self.condition_25, msg_ts="100.2")
        queue.clock_time["값"] += 109
        pair_connection = queue.enqueue("C1", "100.1", self.condition_26, msg_ts="100.3")
        opened = queue.due(queue.clock_time["값"] + 10_000, 0)
        assert [j.id for j in opened] == [pair_connection]
        assert first_item != pair_connection
        assert self.condition_25 in opened[0].condition
        assert self.condition_26 in opened[0].condition

    def test_done_report_not_sent_when_only_earlier_condition_is_met(self, queue: clocked_queue) -> None:
        queue.enqueue("C1", "100.1", self.condition_25, msg_ts="100.2")
        queue.enqueue("C1", "100.1", self.condition_26, msg_ts="100.3")
        publish = fake_publish()
        main_condition: list[str] = []

        def run(job: WatchJob, outcome: WatchOutcome) -> EngineResponse:
            main_condition.append(job.condition)
            return response(ok=True, body=WATCH_STILL_TAG)

        queue.clock_time["값"] += 10_000
        checker(queue=queue, run_check=run, publish=publish).check_once()
        assert publish.post_history == []
        assert len(main_condition) == 1

    def test_if_a_later_watch_is_open_the_earlier_watch_is_quietly_closed(
        self, queue: clocked_queue, database: Database,
    ) -> None:
        # Builds the pre-merge case of two rows left open by an older version.
        earlier_thread = queue.enqueue("C1", "100.1", self.condition_25, msg_ts="100.2")
        with database.connect() as connection:
            connection.execute(
                "INSERT INTO watch_jobs (channel, thread_ts, condition, created_at, last_run, "
                "done, msg_ts, checks, trust_level, extra, workdir, run_id, due_at) "
                "VALUES ('C1', '100.1', ?, 1001, NULL, 0, '100.3', 0, 0, '', '', '', NULL)",
                (self.condition_26,),
            )
        audit = fake_audit()
        publish = fake_publish()

        def run(job: WatchJob, outcome: WatchOutcome) -> EngineResponse:
            if job.id == earlier_thread:
                return response(ok=True, body="재기동을 확인했습니다 " + WATCH_DONE_TAG)
            return response(ok=True, body=WATCH_STILL_TAG)

        queue.clock_time["값"] += 10_000
        checker(queue=queue, run_check=run, publish=publish, audit=audit).check_once()
        assert publish.post_history == []
        remaining = queue.due(queue.clock_time["값"] + 10_000, 0)
        assert [j.condition for j in remaining] == [self.condition_26]
        assert any(r[0] == WATCH_FINISHED_KIND and r[1].get("deferred_to") for r in audit.audit_records)

    def test_reports_once_when_merged_watches_are_all_satisfied(self, queue: clocked_queue) -> None:
        queue.enqueue("C1", "100.1", self.condition_25, msg_ts="100.2")
        queue.enqueue("C1", "100.1", self.condition_26, msg_ts="100.3")
        publish = fake_publish()
        queue.clock_time["값"] += 10_000
        checker(
            queue=queue, publish=publish,
            run_check=records_and_responds([], response(ok=True, body="모두 확인했습니다 " + WATCH_DONE_TAG)),
        ).check_once()
        assert len(publish.post_history) == 1
        assert queue.due(queue.clock_time["값"] + 10_000, 0) == []

    def test_result_file_watches_are_not_merged(self, queue: clocked_queue) -> None:
        queue.enqueue("C1", "100.1", "배치 A", msg_ts="100.2", run_id="aaa")
        queue.enqueue("C1", "100.1", "배치 B", msg_ts="100.3", run_id="bbb")
        assert len(queue.due(queue.clock_time["값"] + 10_000, 0)) == 2

    def test_later_watch_with_different_target_does_not_block_earlier_watchs_report(self, queue: clocked_queue) -> None:
        queue.enqueue("C1", "100.1", "dag_id=ingest_orders_daily run 확인", msg_ts="100.2")
        queue.enqueue("C1", "100.1", "dag_id=billing_export_weekly run 확인", msg_ts="100.3")
        publish = fake_publish()

        def run(job: WatchJob, outcome: WatchOutcome) -> EngineResponse:
            if "ingest" in job.condition:
                return response(ok=True, body="ingest 끝났습니다 " + WATCH_DONE_TAG)
            return response(ok=True, body=WATCH_STILL_TAG)

        queue.clock_time["값"] += 10_000
        checker(queue=queue, run_check=run, publish=publish).check_once()
        assert len(publish.post_history) == 1

    def test_confirmation_instruction_demands_a_direct_check_per_condition(self) -> None:
        from slack_cli_agent.reliability.watchrunner import watch_check_prompt

        instruction = watch_check_prompt("재기동")
        assert "이전 프로세스가 종료" in instruction
        assert "하나라도 확인하지 못했으면 끝나지 않은 것" in instruction

    def test_does_not_merge_earlier_watch_with_different_permission(self, queue: clocked_queue) -> None:
        # A check turn runs at the row's trust, so merging a general condition into an owner row escalates it.
        from slack_cli_agent.auth.principal import TrustLevel

        queue.enqueue("C1", "100.1", self.condition_25, msg_ts="100.2", trust=TrustLevel.GENERAL)
        queue.enqueue("C1", "100.1", self.condition_26, msg_ts="100.3", trust=TrustLevel.OWNER)
        opened = queue.due(queue.clock_time["값"] + 10_000, 0)
        assert len(opened) == 2
        owner_row = next(j for j in opened if j.trust is TrustLevel.OWNER)
        assert self.condition_25 not in owner_row.condition
        assert queue.open_siblings(next(j for j in opened if j.trust is TrustLevel.GENERAL)) == []

    def test_rerunning_same_message_does_not_close_other_watches(
        self, queue: clocked_queue, database: Database,
    ) -> None:
        pair_connection = queue.enqueue("C1", "100.1", self.condition_26, msg_ts="100.3")
        with database.connect() as connection:
            connection.execute(
                "INSERT INTO watch_jobs (channel, thread_ts, condition, created_at, last_run, "
                "done, msg_ts, checks, trust_level, extra, workdir, run_id, due_at) "
                "VALUES ('C1', '100.1', ?, 1001, NULL, 0, '100.9', 0, 0, '', '', '', NULL)",
                (self.condition_25,),
            )
        assert queue.enqueue("C1", "100.1", self.condition_26, msg_ts="100.3") == pair_connection
        assert len(queue.due(queue.clock_time["값"] + 10_000, 0)) == 2


class TestWatchRecordPerModelUsage:
    """A watch check is an engine call too, so it has to show up in per-model usage."""

    def test_it_leaves_the_per_model_table_and_the_session(self, queue) -> None:
        from slack_cli_agent.engine.base import ModelUsage
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        response_value = replace(
            response(ok=True, body=f"아직입니다 {WATCH_STILL_TAG}"), session_id="ws1",
            model_usage={"claude-haiku-4-5": ModelUsage(output_tokens=9, cost_usd=0.002)},
        )
        audit = fake_audit()
        c = checker(queue=queue, run_check=lambda job, outcome: response_value, audit=audit)
        queue.clock_time["값"] = 2000.0
        c.check_once()
        record = dict(audit.audit_records)[WATCH_CHECKED_KIND]
        assert record["model_usage"]["claude-haiku-4-5"]["output_tokens"] == 9
        assert record["session_id"] == "ws1"

    def test_the_usage_of_a_duplicate_verdict_call_is_also_recorded_separately(self, queue) -> None:
        """The supersede call has no result row of its own, so it was missing from usage totals."""
        from slack_cli_agent.engine.base import ModelUsage
        from slack_cli_agent.observability.audit import ENGINE_SPEND_KIND
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        audit = fake_audit()
        verdict = replace(
            response(ok=True, body=WATCH_SUPERSEDED_TAG), session_id="v1",
            model_usage={"claude-haiku-4-5": ModelUsage(output_tokens=3, cost_usd=0.001)},
        )
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            thread_activity=fake_thread_activity(restated=True), audit=audit,
            run_supersede_check=lambda job, transcript, draft: verdict,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()
        [record] = [f for k, f in audit.audit_records if k == ENGINE_SPEND_KIND]
        assert record["purpose"] == "watch_supersede_check"
        assert record["model_usage"]["claude-haiku-4-5"]["output_tokens"] == 3

    def test_no_usage_row_is_left_when_there_is_no_table(self, queue) -> None:
        from slack_cli_agent.observability.audit import ENGINE_SPEND_KIND
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        audit = fake_audit()
        c = checker(
            queue=queue,
            run_check=lambda job, outcome: response(ok=True, body=f"배포됐습니다 {WATCH_DONE_TAG}"),
            thread_activity=fake_thread_activity(restated=True), audit=audit,
            run_supersede_check=lambda job, transcript, draft: response(ok=True, body=WATCH_SUPERSEDED_TAG),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()
        assert not [k for k, _ in audit.audit_records if k == ENGINE_SPEND_KIND]


class TestAdditionalReportTargets:
    """When a condition names another channel thread as a report target, the runner posts there, not the check turn."""

    condition = (
        "재판정 결과를 C0EXAMPLE01 스레드와 test-weather-simul(C0EXAMPLE02) "
        "착수 글 스레드 1794105022.126019 에 보고"
    )

    def _execution(self, queue, trust) -> fake_publish:
        from slack_cli_agent.auth.principal import TrustLevel  # noqa: F401
        queue.enqueue("C0EXAMPLE01", "1794052435.911239", self.condition, trust=trust)
        publish = fake_publish()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body=f"끝났습니다 {WATCH_DONE_TAG}"),
            publish=publish,
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()
        return publish

    def test_owner_watch_posts_same_report_to_other_threads_too(self, queue) -> None:
        from slack_cli_agent.auth.principal import TrustLevel
        publish = self._execution(queue, TrustLevel.OWNER)
        assert [(c, t) for c, t, _, _ in publish.post_history] == [
            ("C0EXAMPLE01", "1794052435.911239"),
            ("C0EXAMPLE02", "1794105022.126019"),
        ]
        assert publish.post_history[0][2] == publish.post_history[1][2] == "끝났습니다"

    def test_posts_only_to_own_thread_if_not_owner(self, queue) -> None:
        from slack_cli_agent.auth.principal import TrustLevel
        publish = self._execution(queue, TrustLevel.GENERAL)
        assert [(c, t) for c, t, _, _ in publish.post_history] == [("C0EXAMPLE01", "1794052435.911239")]

    def test_channel_mention_without_thread_ts_is_not_a_target(self) -> None:
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.reliability.watchrunner import extra_report_targets
        job = WatchJob(
            id=1, channel="C1", thread_ts="1.1", created_at=0.0, last_run=None,
            condition="C0EXAMPLE02 채널 착수 글 확인 후 보고", trust=TrustLevel.OWNER,
        )
        assert extra_report_targets(job) == []

    def test_thread_that_only_confirms_is_not_a_report_target(self) -> None:
        """A thread named only as something to check once received a report."""
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.reliability.watchrunner import extra_report_targets
        job = WatchJob(
            id=1, channel="C0EXAMPLE01", thread_ts="1794287360.612909", created_at=0.0, last_run=None,
            condition=(
                "erp.example.com(192.0.2.147)과 uc.example.com(192.0.2.146)에 curl https 접속이 "
                "다시 응답하는지, 그리고 부릉groupware-support 채널 C0EXAMPLE07 의 스레드 ts "
                "1794287282.909599 에 고성진님 원인 답글이 달렸는지 확인"
            ),
            trust=TrustLevel.OWNER,
        )
        assert extra_report_targets(job) == []

    def test_confirm_turn_guidance_text_says_the_executor_posts_it(self) -> None:
        from slack_cli_agent.reliability.watchrunner import extra_targets_note
        guidance = extra_targets_note([("C0EXAMPLE02", "1794105022.126019")])
        assert "C0EXAMPLE02" in guidance and "권한 밖" in guidance
        assert extra_targets_note([]) == ""


class TestWatchReportStatsFooter:
    """Watch reports in a stats_footer channel carry the same elapsed and model footer as the main reply."""

    @dataclass
    class footer_channel(fake_channel_config):
        stats_footer: bool = False
        model_footer: bool = True

    @dataclass
    class footer_publish(fake_publish):
        def apply_stats_footer(self, body, model, rich, *, elapsed, effort, usage):
            return f"{body}\n\n> 걸린 시간 : {elapsed:.0f}초\n> 실행 모델 : {model}"

    def _runs(self, queue, stats_footer: bool, model_footer: bool = True) -> str:
        queue.enqueue("C1", "111.1", "배포 확인")
        publish = self.footer_publish()
        r = replace(response(ok=True, body=f"끝{WATCH_DONE_TAG}"), elapsed=42.0, model_asked="m-1")
        c = checker(
            queue=queue, run_check=lambda job, outcome: r, publish=publish,
            channel_list=fake_channel_list(
                {"C1": self.footer_channel(rich=True, stats_footer=stats_footer, model_footer=model_footer)}
            ),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()
        return publish.post_history[0][2]

    def test_stats_footer_channel_appends_elapsed_time_to_the_watch_report(self, queue) -> None:
        body = self._runs(queue, True)
        assert "걸린 시간 : 42초" in body
        assert "실행 모델 : m-1" in body

    def test_channel_with_stats_footer_off_is_unchanged(self, queue) -> None:
        assert "걸린 시간" not in self._runs(queue, False)

    def test_channel_with_model_footer_off_gets_no_footer_even_with_stats_footer(self, queue) -> None:
        body = self._runs(queue, True, model_footer=False)
        assert "실행 모델" not in body


class TestClosingReport:
    def test_a_done_report_that_started_as_closing_also_closes_other_watches_in_the_same_thread(self, queue) -> None:
        queue.enqueue("C1", "1.1", "작업 A", msg_ts="1.2")
        queue.enqueue("C1", "1.1", "작업 B", msg_ts="1.3")
        queue.clock_time["값"] += 10_000
        reaction = fake_reaction()
        c = checker(
            queue=queue, reaction=reaction,
            run_check=lambda job, outcome: response(
                ok=True, body=f"종결.\n끝 {WATCH_DONE_TAG}"),
        )
        c.check_once()
        assert queue.open_count() == 0
        assert ("C1", "1.3") in reaction.done_details

    def test_an_unclosed_report_does_not_close_other_watches(self, queue) -> None:
        queue.enqueue("C1", "1.1", "작업 A", msg_ts="1.2")
        queue.enqueue("C1", "1.1", "작업 B", msg_ts="1.3")
        queue.clock_time["값"] += 10_000
        def run_check(job, outcome):
            if job.condition == "작업 A":
                return response(
                    ok=True, body=f"진행 중입니다. 배포는 18:00 쯤 끝날 예정입니다.\n일부 남음 {WATCH_DONE_TAG}"
                )
            return response(ok=True, body=WATCH_STILL_TAG)

        checker(queue=queue, run_check=run_check).check_once()
        assert queue.open_count() == 1

    def test_confirm_turn_prompt_demands_a_closing_form_and_a_reflection_distinction(self) -> None:
        from slack_cli_agent.reliability.watchrunner import watch_check_prompt

        p = watch_check_prompt("배치", WatchOutcome.UNKNOWN)
        assert "진행 중입니다" in p and "끝날 예정" in p and "반영되지 않은 것" in p
        # A decided outcome ends the watch with this report: no next-check promise.
        for outcome in (WatchOutcome.FAILED, WatchOutcome.SUCCEEDED):
            p = watch_check_prompt("배치", outcome)
            assert "종결" in p and "실패 : <남은 일>" in p and "반영되지 않은 것" in p
            assert "끝날 예정" not in p
