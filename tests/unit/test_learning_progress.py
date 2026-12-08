"""Per-channel day progress: one channel's failure must not mark the whole day done."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from slack_cli_agent.learning.decoder import ChannelAnalysisResult
from slack_cli_agent.learning.progress import (
    MAX_ATTEMPTS,
    ChannelFailure,
    DayProgress,
    FailureKind,
    ProgressStore,
)

NOW = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
DAY = "2026-09-14"


def failure(channel: str, kind: FailureKind = FailureKind.ENGINE_FAILED, attempts: int = 1) -> ChannelFailure:
    return ChannelFailure(channel=channel, kind=kind, detail="사유", attempts=attempts)


class TestNextRoundTargets:
    def test_a_finished_channel_is_not_iterated_again(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()})
        assert progress.pending(["공지", "잡담"], NOW) == ("잡담",)

    def test_done_if_analysis_succeeded_even_if_nothing_to_extract(self) -> None:
        """Retrying because the items are empty gets the same answer back on every pass."""
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult(note="배울 게 없다")})
        assert progress.pending(["공지"], NOW) == ()

    def test_failed_channel_runs_again(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": failure("잡담")})
        assert progress.pending(["공지", "잡담"], NOW) == ("공지", "잡담")

    def test_general_failure_past_attempt_upper_bound_does_not_run_more(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": failure("잡담", attempts=MAX_ATTEMPTS)})
        assert progress.pending(["잡담"], NOW) == ()

    def test_limit_exhaustion_keeps_running_even_past_the_upper_bound(self) -> None:
        """Approving the switch is what clears it, so giving up makes the approval meaningless."""
        progress = DayProgress(
            day=DAY, failures={"잡담": failure("잡담", FailureKind.USAGE_LIMIT, attempts=MAX_ATTEMPTS + 5)})
        assert progress.pending(["잡담"], NOW) == ("잡담",)


class TestCompletionVerdict:
    def test_all_succeeding_means_finished(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()}).with_reported()
        assert progress.settled is True

    def test_not_finished_if_retry_remains(self) -> None:
        assert DayProgress(day=DAY, failures={"잡담": failure("잡담")}).settled is False

    def test_only_given_up_failures_remaining_means_finished(self) -> None:
        """Left incomplete forever, that day keeps coming up as a candidate."""
        progress = DayProgress(day=DAY, failures={"잡담": failure("잡담", attempts=MAX_ATTEMPTS)})
        assert progress.with_reported().settled is True


class TestDayNotAnnouncedIsNotFinished:
    def test_unnotified_result_means_not_finished(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()})
        assert progress.settled is False

    def test_after_notifying_it_is_finished(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()}).with_reported()
        assert progress.settled is True

    def test_given_up_failure_must_also_be_notified_to_be_finished(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": failure("잡담", attempts=MAX_ATTEMPTS)})
        assert progress.settled is False
        assert progress.with_reported().settled is True


class TestMergesOneRoundResults:
    def test_successes_accumulate_and_that_channels_failures_are_cleared(self) -> None:
        before = DayProgress(day=DAY, failures={"잡담": failure("잡담")})
        after = before.with_round({"잡담": ChannelAnalysisResult(corrections=("고침",))}, (), NOW)
        assert after.failures == {}
        assert after.completed["잡담"].corrections == ("고침",)

    def test_same_channel_failing_again_increments_attempt_count(self) -> None:
        before = DayProgress(day=DAY, failures={"잡담": failure("잡담", attempts=2)})
        after = before.with_round({}, (failure("잡담"),), NOW)
        assert after.failures["잡담"].attempts == 3

    def test_previous_round_success_is_not_erased(self) -> None:
        before = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult(corrections=("앞",))})
        after = before.with_round({"잡담": ChannelAnalysisResult()}, (), NOW)
        assert set(after.completed) == {"공지", "잡담"}


class TestQuotaExhaustionDoesNotDeductFromGeneralFailureCount:
    def test_two_general_failures_after_limit_exhaustion_are_not_given_up_yet(self) -> None:
        progress = DayProgress(day=DAY).with_round({}, (failure("잡담", FailureKind.USAGE_LIMIT),), NOW)
        for _ in range(2):
            progress = progress.with_round({}, (failure("잡담"),), NOW)
        assert progress.failures["잡담"].retryable is True

    def test_gives_up_when_only_general_failures_reach_upper_bound(self) -> None:
        progress = DayProgress(day=DAY)
        for _ in range(MAX_ATTEMPTS):
            progress = progress.with_round({}, (failure("잡담"),), NOW)
        assert progress.failures["잡담"].retryable is False


class TestChannelVanishedFromRecord:
    def test_failure_of_that_channel_is_cleaned_up(self) -> None:
        """A channel whose records to analyze are gone, left incomplete, means the day never finishes."""
        progress = DayProgress(day=DAY, failures={"잡담": failure("잡담")})
        assert progress.restricted_to(["공지"]).failures == {}

    def test_failures_of_remaining_channels_stay_as_they_are(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": failure("잡담")})
        assert set(progress.restricted_to(["잡담"]).failures) == {"잡담"}


class TestSameFailureNotReannounced:
    def test_unnotified_failure_means_something_to_notify(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": failure("잡담")})
        assert progress.unnotified_failures() == (failure("잡담"),)

    def test_does_not_notify_again_same_reason_already_notified(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": failure("잡담")})
        assert progress.with_reported().unnotified_failures() == ()

    def test_notifies_again_if_reason_changes(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": failure("잡담")}).with_reported()
        change = progress.with_round({}, (failure("잡담", FailureKind.USAGE_LIMIT),), NOW)
        assert change.unnotified_failures()[0].kind is FailureKind.USAGE_LIMIT


class TestLeftAsFile:
    def test_what_was_saved_comes_back_unchanged(self, tmp_path: Path) -> None:
        store = ProgressStore(tmp_path / "progress")
        progress = DayProgress(
            day=DAY,
            completed={"공지": ChannelAnalysisResult(channel_facts=("사실",), note="메모")},
            failures={"잡담": failure("잡담", FailureKind.USAGE_LIMIT, attempts=2)},
        ).with_reported()
        store.save(progress)

        read_state = store.load(DAY)
        assert read_state.completed["공지"].channel_facts == ("사실",)
        assert read_state.completed["공지"].note == "메모"
        assert read_state.failures["잡담"].kind is FailureKind.USAGE_LIMIT
        assert read_state.failures["잡담"].attempts == 2
        assert read_state.unnotified_failures() == ()

    def test_attempt_count_0_does_not_become_1_on_restart(self, tmp_path: Path) -> None:
        """A zero attempt count must not be read as missing and become 1 after a restart."""
        store = ProgressStore(tmp_path / "progress")
        store.save(DayProgress(day=DAY).with_round({}, (failure("잡담", FailureKind.USAGE_LIMIT),), NOW))
        assert store.load(DAY).failures["잡담"].attempts == 0

    def test_a_day_left_unfinished_can_be_found(self, tmp_path: Path) -> None:
        store = ProgressStore(tmp_path / "progress")
        store.save(DayProgress(day="2026-09-14", failures={"잡담": failure("잡담")}))
        store.save(DayProgress(day="2026-09-15", completed={"공지": ChannelAnalysisResult()}).with_reported())
        assert store.unsettled_days() == ("2026-09-14",)

    def test_without_a_progress_record_there_is_no_incomplete_item_either(self, tmp_path: Path) -> None:
        assert ProgressStore(tmp_path / "progress").unsettled_days() == ()

    def test_day_without_record_is_empty_state(self, tmp_path: Path) -> None:
        progress = ProgressStore(tmp_path / "progress").load(DAY)
        assert progress.day == DAY
        assert progress.completed == {}
        assert progress.failures == {}

    def test_a_broken_file_is_read_as_an_empty_state(self, tmp_path: Path) -> None:
        """Being unable to read progress is no reason to throw away that day's learning wholesale."""
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text("{깨짐", encoding="utf-8")
        assert ProgressStore(directory).load(DAY).completed == {}

    def test_a_day_with_a_broken_file_is_not_considered_finished(self, tmp_path: Path) -> None:
        """An unreadable file must not look like an empty state; the worst case is re-analysis."""
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text("{깨짐", encoding="utf-8")
        store = ProgressStore(directory)
        assert store.load(DAY).settled is False
        assert store.unsettled_days() == (DAY,)

    def test_file_with_broken_values_also_raises_no_exception(self, tmp_path: Path) -> None:
        """Valid JSON syntax with odd values raises and stops the batch tick."""
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(
            '{"failures": {"잡담": {"kind": "없는종류", "attempts": "숫자아님"}}}', encoding="utf-8")
        assert ProgressStore(directory).load(DAY).settled is False


class TestReasonKinds:
    @pytest.mark.parametrize("kind", list(FailureKind))
    def test_each_reason_has_human_readable_phrase(self, kind: FailureKind) -> None:
        """Adding a kind without wording sends the raw code name out in the notification."""
        assert kind.description


class TestRetryInterval:
    def test_not_candidate_before_retry_clock_time(self) -> None:
        progress = DayProgress(day=DAY).with_round({}, (failure("잡담", FailureKind.USAGE_LIMIT),), NOW)
        assert progress.pending(["잡담"], NOW + timedelta(minutes=1)) == ()

    def test_candidate_again_after_retry_clock_time_passes(self) -> None:
        progress = DayProgress(day=DAY).with_round({}, (failure("잡담", FailureKind.USAGE_LIMIT),), NOW)
        late = NOW + FailureKind.USAGE_LIMIT.retry_delay + timedelta(seconds=1)
        assert progress.pending(["잡담"], late) == ("잡담",)

    def test_a_channel_that_has_never_run_is_a_candidate_right_away(self) -> None:
        assert DayProgress(day=DAY).pending(["잡담"], NOW) == ("잡담",)

    def test_day_is_not_finished_even_while_waiting(self) -> None:
        progress = DayProgress(day=DAY).with_round({}, (failure("잡담", FailureKind.USAGE_LIMIT),), NOW)
        assert progress.settled is False

class TestBrokenFileJudgedAsWholeContract:
    def writing(self, tmp_path: Path, payload: str) -> ProgressStore:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(payload, encoding="utf-8")
        return ProgressStore(directory)

    def test_unreadable_when_retry_clock_time_format_broken(self, tmp_path: Path) -> None:
        """Without filtering on read, pending raises ValueError and stops the batch."""
        store = self.writing(tmp_path, '{"completed": {}, "notified": [], "announced": [], "failures": '
                          '{"잡담": {"kind": "usage_limit", "detail": "", "attempts": 0,'
                          ' "next_retry_at": "시각아님"}}}')
        assert store.load(DAY).readable is False
        assert store.load(DAY).pending(["잡담"], NOW) == ("잡담",)

    def test_retry_time_without_timezone_is_also_unreadable(self, tmp_path: Path) -> None:
        """Comparing naive and aware datetimes raises TypeError."""
        store = self.writing(tmp_path, '{"completed": {}, "notified": [], "announced": [], "failures": '
                          '{"잡담": {"kind": "usage_limit", "detail": "", "attempts": 0,'
                          ' "next_retry_at": "2026-09-14T10:00:00"}}}')
        assert store.load(DAY).readable is False

    def test_unreadable_when_a_required_item_is_missing(self, tmp_path: Path) -> None:
        assert self.writing(tmp_path, "{}").load(DAY).readable is False

    def test_unreadable_when_item_form_differs(self, tmp_path: Path) -> None:
        store = self.writing(tmp_path, '{"completed": [], "failures": {}, "notified": [], "announced": []}')
        assert store.load(DAY).readable is False

    def test_analysis_result_form_differs_means_unreadable(self, tmp_path: Path) -> None:
        store = self.writing(tmp_path, '{"completed": {"공지": {"writing_style": "목록아님",'
                          ' "channel_facts": [], "corrections": [], "note": ""}},'
                          ' "failures": {}, "notified": [], "announced": []}')
        assert store.load(DAY).readable is False


class TestPendingDays:
    def test_standing_by_before_retry_clock_time(self) -> None:
        progress = DayProgress(day=DAY).with_round(
            {}, (failure("잡담", FailureKind.USAGE_LIMIT),), NOW).with_reported()
        assert progress.waiting(NOW + timedelta(minutes=1)) is True

    def test_not_standing_by_after_retry_clock_time_passes(self) -> None:
        progress = DayProgress(day=DAY).with_round(
            {}, (failure("잡담", FailureKind.USAGE_LIMIT),), NOW).with_reported()
        late = NOW + FailureKind.USAGE_LIMIT.retry_delay + timedelta(seconds=1)
        assert progress.waiting(late) is False

    def test_no_record_means_not_standby(self) -> None:
        assert DayProgress(day=DAY).waiting(NOW) is False

    def test_only_given_up_failures_is_not_standby(self) -> None:
        progress = DayProgress(
            day=DAY, failures={"잡담": failure("잡담", attempts=MAX_ATTEMPTS)}).with_reported()
        assert progress.waiting(NOW) is False

    def test_unnotified_failure_means_not_standby(self) -> None:
        """A day with unnotified failures is not waiting, or the notify retry slips by the analysis retry interval."""
        progress = DayProgress(day=DAY).with_round({}, (failure("잡담", FailureKind.USAGE_LIMIT),), NOW)
        assert progress.waiting(NOW + timedelta(minutes=1)) is False

    def test_after_notifying_it_is_standby_again(self) -> None:
        progress = DayProgress(day=DAY).with_round(
            {}, (failure("잡담", FailureKind.USAGE_LIMIT),), NOW).with_reported()
        assert progress.waiting(NOW + timedelta(minutes=1)) is True

    def test_a_day_that_could_not_be_read_is_not_standby(self, tmp_path: Path) -> None:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text("{깨짐", encoding="utf-8")
        assert ProgressStore(directory).is_waiting(DAY, NOW) is False

class TestValueTypesAreAlsoContract:
    def failure_file(self, tmp_path: Path, item: str) -> ProgressStore:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(
            '{"completed": {}, "notified": [], "announced": [], "failures": {"잡담": ' + item + "}}", encoding="utf-8")
        return ProgressStore(directory)

    def test_negative_attempt_count_is_unreadable(self, tmp_path: Path) -> None:
        store = self.failure_file(
            tmp_path, '{"kind": "engine_failed", "detail": "", "attempts": -100, "next_retry_at": ""}')
        assert store.load(DAY).readable is False

    def test_non_integer_attempt_count_is_unreadable(self, tmp_path: Path) -> None:
        store = self.failure_file(
            tmp_path, '{"kind": "engine_failed", "detail": "", "attempts": "2", "next_retry_at": ""}')
        assert store.load(DAY).readable is False

    def test_unreadable_if_reason_description_is_not_string(self, tmp_path: Path) -> None:
        store = self.failure_file(
            tmp_path, '{"kind": "engine_failed", "detail": 3, "attempts": 1, "next_retry_at": ""}')
        assert store.load(DAY).readable is False

    def test_unreadable_when_retry_clock_time_is_not_string(self, tmp_path: Path) -> None:
        store = self.failure_file(
            tmp_path, '{"kind": "engine_failed", "detail": "", "attempts": 1, "next_retry_at": false}')
        assert store.load(DAY).readable is False

    def test_notification_record_element_not_a_string_is_unreadable(self, tmp_path: Path) -> None:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(
            '{"completed": {}, "failures": {}, "notified": [1], "announced": []}', encoding="utf-8")
        assert ProgressStore(directory).load(DAY).readable is False

    def test_analysis_result_element_not_string_means_unreadable(self, tmp_path: Path) -> None:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(
            '{"completed": {"공지": {"writing_style": [1], "channel_facts": [],'
            ' "corrections": [], "note": ""}}, "failures": {}, "notified": [], "announced": []}', encoding="utf-8")
        assert ProgressStore(directory).load(DAY).readable is False

    def test_a_note_that_is_not_a_string_counts_as_unreadable(self, tmp_path: Path) -> None:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(
            '{"completed": {"공지": {"writing_style": [], "channel_facts": [],'
            ' "corrections": [], "note": 5}}, "failures": {}, "notified": [], "announced": []}', encoding="utf-8")
        assert ProgressStore(directory).load(DAY).readable is False

class TestContradictoryStateIsReadFailure:
    def test_unreadable_when_a_channel_is_in_both_done_and_failure(self, tmp_path: Path) -> None:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(
            '{"completed": {"잡담": {"writing_style": [], "channel_facts": [],'
            ' "corrections": [], "note": ""}},'
            ' "failures": {"잡담": {"kind": "engine_failed", "detail": "",'
            ' "attempts": 1, "next_retry_at": ""}}, "notified": [], "announced": []}', encoding="utf-8")
        assert ProgressStore(directory).load(DAY).readable is False

class TestAnnouncedAnalysisResultRecorded:
    def test_unnotified_result_comes_out(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()})
        assert set(progress.unannounced_results()) == {"공지"}

    def test_notified_result_does_not_come_out_again(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()}).with_reported()
        assert progress.unannounced_results() == {}

    def test_only_channels_newly_finished_after_notifying_come_out(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()}).with_reported()
        later = progress.with_round({"잡담": ChannelAnalysisResult()}, (), NOW)
        assert set(later.unannounced_results()) == {"잡담"}

    def test_record_remains_as_file(self, tmp_path: Path) -> None:
        store = ProgressStore(tmp_path / "progress")
        store.save(DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()}).with_reported())
        assert store.load(DAY).unannounced_results() == {}
