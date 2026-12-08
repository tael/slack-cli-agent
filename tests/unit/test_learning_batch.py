from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from slack_cli_agent.learning.analyzer import (
    ChannelAnalysis,
    ChannelAnalysisResult,
    ProposalBuilder,
)
from slack_cli_agent.learning.apply import LearningApplier
from slack_cli_agent.learning.batch import LearningBatch
from slack_cli_agent.learning.gate import CarryStore, GatePolicy, LearningGate
from slack_cli_agent.learning.ports import DayArchives
from slack_cli_agent.learning.progress import (
    MAX_ATTEMPTS,
    ChannelFailure,
    FailureKind,
    ProgressStore,
)
from slack_cli_agent.learning.proposal import ProposalStore
from slack_cli_agent.learning.render import ProposalRenderer

DAY = "2026-09-14"


class FakeArchives:
    def __init__(self, data: Mapping[str, str] | None = None) -> None:
        self._data = {"공지": "오늘 응답 기록 전문"} if data is None else data
        self.unreadable: set[str] = set()

    def read_day(self, day: str) -> DayArchives:
        return DayArchives(texts=self._data, unreadable=frozenset(self.unreadable))


class FakeReactions:
    def __init__(
        self,
        data: Mapping[str, Sequence[Mapping[str, object]]] | None = None,
        *,
        raise_error: bool = False,
    ) -> None:
        self._data = data or {}
        self._raise = raise_error

    def collect(self, texts: Mapping[str, str]) -> Mapping[str, Sequence[Mapping[str, object]]]:
        if self._raise:
            raise RuntimeError("슬랙 conversations.replies 호출 실패")
        return self._data


class FakeAnalyzer:
    def __init__(
        self,
        result: ChannelAnalysisResult | None = None,
        *,
        fail_reason: str | None = None,
        fail_channels: set[str] | None = None,
        fail_kind: FailureKind = FailureKind.ENGINE_FAILED,
    ) -> None:
        self._result = result if result is not None else ChannelAnalysisResult(
            channel_facts=("9월 회의는 매주 화요일이다",),
        )
        self._fail_reason = fail_reason
        self.fail_channels = fail_channels if fail_channels is not None else set()
        self.fail_kind = fail_kind
        self.calls: list[str] = []
        self.texts: list[str] = []

    def analyze_channel(
        self, day: str, channel_name: str, archive_text: str,
        reactions: Sequence[Mapping[str, object]],
    ) -> ChannelAnalysis:
        self.calls.append(channel_name)
        self.texts.append(archive_text)
        if self._fail_reason is not None or channel_name in self.fail_channels:
            return ChannelAnalysis.failed(ChannelFailure(
                channel=channel_name, kind=self.fail_kind,
                detail=self._fail_reason or "사유",
            ))
        return ChannelAnalysis.succeeded(self._result)


class Recorder:
    def __init__(self, *, fail: bool = False, result: bool = True) -> None:
        self.calls: list[str] = []
        self._fail = fail
        self._result = result

    def __call__(self, text: str) -> bool:
        if self._fail:
            raise RuntimeError("슬랙 chat.postMessage 실패")
        self.calls.append(text)
        return self._result


def make_clock(moment: datetime) -> Callable[[], datetime]:
    return lambda: moment


class mutable_clock:
    def __init__(self, moment: datetime) -> None:
        self.now = moment

    def __call__(self) -> datetime:
        return self.now

    def until_next_retry(self) -> None:
        self.now += timedelta(hours=1)


def make_batch(
    tmp_path: Path,
    *,
    archives: FakeArchives | None = None,
    reactions: FakeReactions | None = None,
    analyzer_result: ChannelAnalysisResult | None = None,
    analyzer_fail: str | None = None,
    analyzer: FakeAnalyzer | None = None,
    notify: Recorder | None = None,
    clock: object | None = None,
    applier: object | None = None,
    gate: LearningGate | None = None,
    carry: CarryStore | None = None,
) -> tuple[LearningBatch, ProposalStore, Recorder]:
    store = ProposalStore(tmp_path / "proposals")
    applier = applier if applier is not None else LearningApplier(tmp_path / "knowledge", "테스트봇")
    renderer = ProposalRenderer()
    analyzer = analyzer if analyzer is not None else FakeAnalyzer(
        analyzer_result, fail_reason=analyzer_fail)
    builder = ProposalBuilder(analyzer)
    rec = notify if notify is not None else Recorder()
    fixed_clock = clock if clock is not None else make_clock(datetime(2026, 9, 14, 10, 0, tzinfo=UTC))
    batch = LearningBatch(
        archives=archives or FakeArchives(),
        reactions=reactions or FakeReactions(),
        builder=builder,
        store=store,
        progress=ProgressStore(tmp_path / "progress"),
        applier=applier,  # type: ignore[arg-type]
        renderer=renderer,
        notify=rec,
        clock=fixed_clock,  # type: ignore[arg-type]
        gate=gate,
        carry=carry,
    )
    return batch, store, rec


class TestLearningBatch:
    def test_ran_false_without_response_record(self, tmp_path: Path) -> None:
        batch, _store, rec = make_batch(tmp_path, archives=FakeArchives({}))
        report = batch.run(DAY)
        assert report.ran is False
        assert report.reason == "응답 기록이 없다"
        assert report.proposal is None
        assert rec.calls == []

    def test_the_normal_flow_saves_applies_and_notifies(self, tmp_path: Path) -> None:
        batch, store, rec = make_batch(tmp_path)
        report = batch.run(DAY)

        assert report.ran is True
        assert report.proposal is not None
        assert report.proposal.channel_knowledge == {"공지": ("9월 회의는 매주 화요일이다",)}
        assert report.applied == {"공지": 1}
        assert report.notified is True

        outcome = store.latest()
        assert outcome.is_found
        assert outcome.value().day == DAY

        knowledge = (tmp_path / "knowledge" / "공지.md").read_text(encoding="utf-8")
        assert "9월 회의는 매주 화요일이다" in knowledge

        applied_payload = json.loads((tmp_path / "proposals" / f"{DAY}.applied").read_text())
        assert applied_payload["done"] == {"공지": 1}

        assert len(rec.calls) == 1
        text = rec.calls[0]
        assert text.startswith(f"*{DAY} 학습*\n\n")
        assert "지식에 반영했습니다. 공지 1건" in text
        assert f"학습 되돌리기 {DAY}" in text

    def test_a_reaction_lookup_failure_still_continues_the_batch(self, tmp_path: Path) -> None:
        batch, _store, rec = make_batch(tmp_path, reactions=FakeReactions(raise_error=True))
        report = batch.run(DAY)
        assert report.ran is True
        assert report.proposal is not None
        assert report.proposal.has_content is True
        assert rec.calls

    def test_when_there_is_nothing_to_apply_there_is_no_header_or_footer(self, tmp_path: Path) -> None:
        empty_result = ChannelAnalysisResult(note="특별히 배울 게 없었다")
        batch, _store, rec = make_batch(tmp_path, analyzer_result=empty_result)
        report = batch.run(DAY)

        assert report.ran is True
        assert report.proposal is not None
        assert report.proposal.has_content is False
        assert report.applied == {}
        text = rec.calls[0]
        assert not text.startswith(f"*{DAY} 학습*")
        assert "지식에 반영했습니다" not in text
        assert "학습 되돌리기" not in text

    def test_analysis_failure_is_also_ran_true_response_record_existed(self, tmp_path: Path) -> None:
        batch, _store, rec = make_batch(tmp_path, analyzer_fail="분석 실행에 실패했다")
        report = batch.run(DAY)
        assert report.ran is True
        assert report.proposal is not None
        assert report.proposal.has_content is False
        assert report.applied == {}
        assert rec.calls

    def test_notification_send_failure_still_records_applied_as_ran_true(self, tmp_path: Path) -> None:
        rec = Recorder(fail=True)
        batch, store, _ = make_batch(tmp_path, notify=rec)
        report = batch.run(DAY)

        assert report.ran is True
        assert report.notified is False
        assert report.applied == {"공지": 1}
        outcome = store.latest()
        assert outcome.is_found

    def test_omitted_day_made_from_clock(self, tmp_path: Path) -> None:
        moment = datetime(2026, 9, 1, 3, 0, tzinfo=UTC)
        batch, store, _rec = make_batch(
            tmp_path, archives=FakeArchives({"공지": "글"}), clock=make_clock(moment),
        )
        report = batch.run()
        assert report.day == "2026-09-01"
        assert store.latest().value().day == "2026-09-01"

    def test_same_date_already_locked_is_skipped(self, tmp_path: Path) -> None:
        batch, store, rec = make_batch(tmp_path)
        now = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
        assert store.acquire_lock(DAY, now=now) is True

        report = batch.run(DAY)

        assert report.ran is False
        assert report.proposal is None
        assert rec.calls == []
        assert store.acquire_lock(DAY, now=now) is False

    def test_can_run_again_when_lock_released(self, tmp_path: Path) -> None:
        batch, store, rec = make_batch(tmp_path)
        now = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
        store.acquire_lock(DAY, now=now)
        store.release_lock(DAY)

        report = batch.run(DAY)
        assert report.ran is True
        assert rec.calls


class TestProposalStoreLock:
    def test_the_second_lock_attempt_fails(self, tmp_path: Path) -> None:
        store = ProposalStore(tmp_path)
        now = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
        assert store.acquire_lock(DAY, now=now) is True
        assert store.acquire_lock(DAY, now=now) is False

    def test_can_be_taken_again_after_release(self, tmp_path: Path) -> None:
        store = ProposalStore(tmp_path)
        now = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
        assert store.acquire_lock(DAY, now=now) is True
        store.release_lock(DAY)
        assert store.acquire_lock(DAY, now=now) is True

    def test_release_raises_no_exception_even_for_a_missing_lock(self, tmp_path: Path) -> None:
        store = ProposalStore(tmp_path)
        store.release_lock("2026-01-01")

    def test_stale_lock_is_seen_as_dead_process_and_taken_again(self, tmp_path: Path) -> None:
        store = ProposalStore(tmp_path)
        old_now = datetime(2026, 9, 14, 0, 0, tzinfo=UTC)
        assert store.acquire_lock(DAY, now=old_now, stale_after=timedelta(hours=6)) is True

        lock_path = tmp_path / f"{DAY}.lock"
        stale_epoch = old_now.timestamp() - timedelta(hours=7).total_seconds()
        import os

        os.utime(lock_path, (stale_epoch, stale_epoch))

        later = old_now + timedelta(hours=7)
        assert store.acquire_lock(DAY, now=later, stale_after=timedelta(hours=6)) is True

    def test_recent_lock_cannot_be_acquired_again(self, tmp_path: Path) -> None:
        store = ProposalStore(tmp_path)
        now = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
        assert store.acquire_lock(DAY, now=now, stale_after=timedelta(hours=6)) is True
        soon = now + timedelta(hours=1)
        assert store.acquire_lock(DAY, now=soon, stale_after=timedelta(hours=6)) is False

    def test_done_marker_is_separate_from_lock(self, tmp_path: Path) -> None:
        store = ProposalStore(tmp_path)
        assert store.is_done(DAY) is False
        store.mark_done(DAY)
        assert store.is_done(DAY) is True

    def test_does_not_release_a_lock_held_by_someone_else(self, tmp_path: Path) -> None:
        holder = ProposalStore(tmp_path)
        other = ProposalStore(tmp_path)
        now = datetime(2026, 9, 14, 10, 0, tzinfo=UTC)
        assert holder.acquire_lock(DAY, now=now) is True

        other.release_lock(DAY)

        assert (tmp_path / f"{DAY}.lock").exists()
        assert other.acquire_lock(DAY, now=now) is False

    def test_when_the_picked_lock_turns_out_to_be_another_it_is_reverted_and_given_up(self, tmp_path: Path) -> None:
        store = ProposalStore(tmp_path)
        lock_path = tmp_path / f"{DAY}.lock"
        claimed = tmp_path / f"{DAY}.lock.stale-시험"
        claimed.write_text("새워커", encoding="utf-8")

        confirmed = store._confirm_claim(lock_path, claimed, "죽은워커")

        assert confirmed is False
        assert lock_path.read_text(encoding="utf-8") == "새워커"
        assert not claimed.exists()

    def test_when_the_picked_one_is_the_lock_it_tried_to_pick_it_is_removed(self, tmp_path: Path) -> None:
        store = ProposalStore(tmp_path)
        lock_path = tmp_path / f"{DAY}.lock"
        claimed = tmp_path / f"{DAY}.lock.stale-시험"
        claimed.write_text("죽은워커", encoding="utf-8")

        assert store._confirm_claim(lock_path, claimed, "죽은워커") is True
        assert not claimed.exists()
        assert not lock_path.exists()


class FailingApplier:
    def apply(self, proposal: object) -> Mapping[str, int]:
        raise OSError("지식 파일을 쓸 수 없다")


class TestNotificationState:
    def test_if_the_sender_reports_failure_as_a_value_notified_is_false(self, tmp_path: Path) -> None:
        batch, _store, rec = make_batch(tmp_path, notify=Recorder(result=False))
        report = batch.run(DAY)
        assert report.ran is True
        assert report.notified is False
        assert rec.calls != []


class TestCompletionMarker:
    """Judged by the proposal file existing, a day whose apply failed after saving would never rerun."""

    def test_the_normal_flow_is_marked_done(self, tmp_path: Path) -> None:
        batch, store, _ = make_batch(tmp_path)
        batch.run(DAY)
        assert store.is_done(DAY) is True

    def test_marks_done_even_without_response_record(self, tmp_path: Path) -> None:
        batch, store, _ = make_batch(tmp_path, archives=FakeArchives({}))
        report = batch.run(DAY)
        assert report.ran is False
        assert store.is_done(DAY) is True

    def test_if_the_apply_fails_it_is_not_marked_done(self, tmp_path: Path) -> None:
        batch, store, _ = make_batch(tmp_path, applier=FailingApplier())
        with pytest.raises(OSError):
            batch.run(DAY)
        assert store.is_done(DAY) is False

if __name__ == "__main__":
    pytest.main([__file__])


class TestDayWhenOnlyOneChannelFailed:
    """A failed channel must stay retryable; the completion marker must not hide it."""

    def _batch(self, tmp_path: Path, analyzer: FakeAnalyzer, rec: Recorder | None = None):
        self.clock = mutable_clock(datetime(2026, 9, 14, 10, 0, tzinfo=UTC))
        return make_batch(
            tmp_path,
            archives=FakeArchives({"공지": "기록1", "잡담": "기록2"}),
            analyzer=analyzer,
            notify=rec,
            clock=self.clock,
        )

    def test_successful_channel_is_applied(self, tmp_path: Path) -> None:
        batch, store, _rec = self._batch(tmp_path, FakeAnalyzer(fail_channels={"잡담"}))
        batch.run(DAY)
        assert "공지" in store.latest().value().channel_knowledge

    def test_failed_channel_goes_into_notification(self, tmp_path: Path) -> None:
        batch, _store, rec = self._batch(tmp_path, FakeAnalyzer(fail_channels={"잡담"}))
        batch.run(DAY)
        assert "잡담" in rec.calls[0]

    def test_does_not_stamp_that_day_as_done(self, tmp_path: Path) -> None:
        batch, store, _rec = self._batch(tmp_path, FakeAnalyzer(fail_channels={"잡담"}))
        batch.run(DAY)
        assert store.is_done(DAY) is False

    def test_the_next_round_re_analyzes_only_failed_channels(self, tmp_path: Path) -> None:
        analyzer = FakeAnalyzer(fail_channels={"잡담"})
        batch, _store, _rec = self._batch(tmp_path, analyzer)
        batch.run(DAY)
        analyzer.calls.clear()
        self.clock.until_next_retry()
        batch.run(DAY)
        assert analyzer.calls == ["잡담"]

    def test_both_channels_remain_when_failure_clears(self, tmp_path: Path) -> None:
        analyzer = FakeAnalyzer(fail_channels={"잡담"})
        batch, store, _rec = self._batch(tmp_path, analyzer)
        batch.run(DAY)
        analyzer.fail_channels.clear()
        self.clock.until_next_retry()
        batch.run(DAY)

        proposal = store.latest().value()
        assert set(proposal.channel_knowledge) == {"공지", "잡담"}
        assert store.is_done(DAY) is True

    def test_recovery_notification_omits_previously_notified_channel_content(self, tmp_path: Path) -> None:
        """Proposals are rebuilt from the full stored result, so already-notified channels would be sent twice."""
        analyzer = FakeAnalyzer(fail_channels={"잡담"})
        batch, _store, rec = self._batch(tmp_path, analyzer)
        batch.run(DAY)
        analyzer.fail_channels.clear()
        self.clock.until_next_retry()
        batch.run(DAY)

        assert "잡담" in rec.calls[-1]
        assert "공지" not in rec.calls[-1]

    def test_if_the_send_fails_the_next_round_notifies_again(self, tmp_path: Path) -> None:
        """Notifying only this pass's results would never re-send a failed notification."""
        analyzer = FakeAnalyzer()
        rec = Recorder(result=False)
        batch, _store, _rec = self._batch(tmp_path, analyzer, rec)
        batch.run(DAY)
        sent_count = len(rec.calls)
        rec._result = True
        self.clock.until_next_retry()
        batch.run(DAY)
        assert len(rec.calls) == sent_count + 1
        assert "공지" in rec.calls[-1]

    def test_if_the_apply_succeeds_late_that_is_also_notified(self, tmp_path: Path) -> None:
        """A late-succeeding apply must still be announced, not completed silently as already-notified."""
        class late_applier:
            def __init__(self) -> None:
                self.works = False

            def apply(self, proposal):
                return dict.fromkeys(proposal.channel_knowledge, 1) if self.works else {}

        applier = late_applier()
        self.clock = mutable_clock(datetime(2026, 9, 14, 10, 0, tzinfo=UTC))
        batch, _store, rec = make_batch(
            tmp_path,
            archives=FakeArchives({"공지": "기록1", "잡담": "기록2"}),
            analyzer=FakeAnalyzer(fail_channels={"잡담"}),
            clock=self.clock,
            applier=applier,
        )
        batch.run(DAY)
        sent_count = len(rec.calls)
        applier.works = True
        self.clock.until_next_retry()
        batch.run(DAY)

        assert len(rec.calls) == sent_count + 1
        assert "반영했습니다" in rec.calls[-1]
        assert "공지" in rec.calls[-1]

    def test_a_day_whose_send_failed_is_not_stamped_done(self, tmp_path: Path) -> None:
        """Marking the day complete would stop the scheduler from picking it again for re-sending."""
        rec = Recorder(result=False)
        batch, store, _rec = make_batch(
            tmp_path,
            archives=FakeArchives({"공지": "기록1"}),
            analyzer=FakeAnalyzer(),
            notify=rec,
        )
        batch.run(DAY)
        assert store.is_done(DAY) is False

    def test_does_not_mark_done_when_record_is_empty_but_something_is_unnotified(self, tmp_path: Path) -> None:
        """An archive lookup failure looks like no records; the early return must still consult progress state."""
        archives = FakeArchives({"공지": "기록1"})
        rec = Recorder(result=False)
        batch, store, _rec = make_batch(tmp_path, archives=archives, analyzer=FakeAnalyzer(), notify=rec)
        batch.run(DAY)

        archives._data = {}
        rec._result = True
        sent_count = len(rec.calls)
        batch.run(DAY)
        assert len(rec.calls) == sent_count + 1
        assert store.is_done(DAY) is True

    def test_does_not_clear_progress_state_of_channel_whose_reading_failed(self, tmp_path: Path) -> None:
        """A skipped channel looks like one with no records; clearing its state would drop it from retries."""
        archives = FakeArchives({"공지": "기록1", "잡담": "기록2"})
        analyzer = FakeAnalyzer(fail_channels={"잡담"})
        self.clock = mutable_clock(datetime(2026, 9, 14, 10, 0, tzinfo=UTC))
        batch, store, _rec = make_batch(
            tmp_path, archives=archives, analyzer=analyzer, clock=self.clock)
        batch.run(DAY)

        archives._data = {"공지": "기록1"}
        archives.unreadable = {"잡담"}
        self.clock.until_next_retry()
        batch.run(DAY)
        assert store.is_done(DAY) is False

    def test_same_failure_is_not_notified_repeatedly(self, tmp_path: Path) -> None:
        analyzer = FakeAnalyzer(fail_channels={"잡담"}, fail_kind=FailureKind.USAGE_LIMIT)
        batch, _store, rec = self._batch(tmp_path, analyzer)
        batch.run(DAY)
        before = len(rec.calls)
        self.clock.until_next_retry()
        batch.run(DAY)
        assert len(rec.calls) == before

    def test_exceeding_attempt_upper_bound_stamps_done_leaving_failure(self, tmp_path: Path) -> None:
        analyzer = FakeAnalyzer(fail_channels={"잡담"})
        batch, store, _rec = self._batch(tmp_path, analyzer)
        for _ in range(MAX_ATTEMPTS):
            batch.run(DAY)
            self.clock.until_next_retry()
        assert store.is_done(DAY) is True

    def test_limit_exhaustion_does_not_give_up_even_past_the_upper_bound(self, tmp_path: Path) -> None:
        analyzer = FakeAnalyzer(fail_channels={"잡담"}, fail_kind=FailureKind.USAGE_LIMIT)
        batch, store, _rec = self._batch(tmp_path, analyzer)
        for _ in range(MAX_ATTEMPTS + 2):
            batch.run(DAY)
            self.clock.until_next_retry()
        assert store.is_done(DAY) is False


class TestStateRecordOrderAndNotificationPreserved:
    """The marker and progress state are separate files; writing progress first avoids a marker-only window."""

    def test_the_progress_state_is_recorded_before_the_done_marker(self, tmp_path: Path) -> None:
        order: list[str] = []

        class recording_proposal_store(ProposalStore):
            def mark_done(self, day: str):
                order.append("done")
                return super().mark_done(day)

        class recording_progress_store(ProgressStore):
            def save(self, progress):
                order.append("progress")
                return super().save(progress)

        store = recording_proposal_store(tmp_path / "proposals")
        batch = LearningBatch(
            archives=FakeArchives({"공지": "기록1"}),
            reactions=FakeReactions(),
            builder=ProposalBuilder(FakeAnalyzer()),
            store=store,
            progress=recording_progress_store(tmp_path / "progress"),
            applier=LearningApplier(tmp_path / "knowledge", "테스트봇"),
            renderer=ProposalRenderer(),
            notify=Recorder(),
            clock=make_clock(datetime(2026, 9, 14, 10, 0, tzinfo=UTC)),
        )
        batch.run(DAY)
        assert order[-1] == "done"
        assert "progress" in order[:-1]

    def test_notification_delivery_failure_notifies_again_next_round(self, tmp_path: Path) -> None:
        rec = Recorder(result=False)
        analyzer = FakeAnalyzer(fail_channels={"잡담"}, fail_kind=FailureKind.USAGE_LIMIT)
        clock = mutable_clock(datetime(2026, 9, 14, 10, 0, tzinfo=UTC))
        batch, _store, _ = make_batch(
            tmp_path, archives=FakeArchives({"공지": "기록1", "잡담": "기록2"}),
            analyzer=analyzer, notify=rec, clock=clock,
        )
        batch.run(DAY)
        clock.until_next_retry()
        batch.run(DAY)
        assert len(rec.calls) == 2

    def test_channel_vanished_from_record_never_keeps_the_day_unfinished(self, tmp_path: Path) -> None:
        archives = FakeArchives({"공지": "기록1", "잡담": "기록2"})
        analyzer = FakeAnalyzer(fail_channels={"잡담"}, fail_kind=FailureKind.USAGE_LIMIT)
        batch, store, _rec = make_batch(tmp_path, archives=archives, analyzer=analyzer)
        batch.run(DAY)
        archives._data = {"공지": "기록1"}

        batch.run(DAY)
        assert store.is_done(DAY) is True


class TestProgressStateRecordedBeforeApplying:
    """A crash right after apply would re-analyze the channel and could duplicate same-day knowledge."""

    def _ordered_record_batch(self, tmp_path: Path, order: list[str]):
        class record_applier(LearningApplier):
            def apply(self, proposal):
                order.append("apply")
                return super().apply(proposal)

        class recording_progress_store(ProgressStore):
            def save(self, progress):
                order.append("progress")
                return super().save(progress)

        return LearningBatch(
            archives=FakeArchives({"공지": "기록1"}),
            reactions=FakeReactions(),
            builder=ProposalBuilder(FakeAnalyzer()),
            store=ProposalStore(tmp_path / "proposals"),
            progress=recording_progress_store(tmp_path / "progress"),
            applier=record_applier(tmp_path / "knowledge", "테스트봇"),
            renderer=ProposalRenderer(),
            notify=Recorder(),
            clock=make_clock(datetime(2026, 9, 14, 10, 0, tzinfo=UTC)),
        )

    def test_the_progress_state_comes_before_the_application(self, tmp_path: Path) -> None:
        order: list[str] = []
        self._ordered_record_batch(tmp_path, order).run(DAY)
        assert order.index("progress") < order.index("apply")

    def test_even_if_interrupted_after_applying_it_does_not_analyze_again(self, tmp_path: Path) -> None:
        analyzer = FakeAnalyzer()
        batch, store, _rec = make_batch(
            tmp_path, archives=FakeArchives({"공지": "기록1"}), analyzer=analyzer)
        batch.run(DAY)
        (tmp_path / "proposals" / f"{DAY}.done").unlink()
        analyzer.calls.clear()

        report = batch.run(DAY)

        assert analyzer.calls == []
        assert store.is_done(DAY) is True
        assert report.proposal is not None
        assert report.proposal.has_content is True


class TestChannelWhereReadingFailed:
    """A skipped channel looks like one with no records; without recording it the day would be marked complete."""

    def _batch(self, tmp_path: Path, archives: FakeArchives):
        self.clock = mutable_clock(datetime(2026, 9, 14, 10, 0, tzinfo=UTC))
        return make_batch(tmp_path, archives=archives, analyzer=FakeAnalyzer(), clock=self.clock)

    def test_channel_unreadable_from_the_start_is_not_stamped_done(self, tmp_path: Path) -> None:
        archives = FakeArchives({"공지": "기록1"})
        archives.unreadable = {"잡담"}
        batch, store, _rec = self._batch(tmp_path, archives)
        batch.run(DAY)
        assert store.is_done(DAY) is False

    def test_an_unreadable_channel_is_carried_in_the_notification(self, tmp_path: Path) -> None:
        archives = FakeArchives({"공지": "기록1"})
        archives.unreadable = {"잡담"}
        batch, _store, rec = self._batch(tmp_path, archives)
        batch.run(DAY)
        assert "잡담" in rec.calls[0]

    def test_failing_to_read_everything_is_not_marked_done(self, tmp_path: Path) -> None:
        archives = FakeArchives({})
        archives.unreadable = {"잡담"}
        batch, store, _rec = self._batch(tmp_path, archives)
        batch.run(DAY)
        assert store.is_done(DAY) is False

    def test_analyzes_at_that_point_when_it_becomes_readable_again(self, tmp_path: Path) -> None:
        archives = FakeArchives({"공지": "기록1"})
        archives.unreadable = {"잡담"}
        batch, store, _rec = self._batch(tmp_path, archives)
        batch.run(DAY)

        archives._data = {"공지": "기록1", "잡담": "기록2"}
        archives.unreadable = set()
        self.clock.until_next_retry()
        batch.run(DAY)
        assert set(store.latest().value().channel_knowledge) == {"공지", "잡담"}
        assert store.is_done(DAY) is True

    def test_the_result_remains_even_if_a_finished_channel_becomes_unreadable(self, tmp_path: Path) -> None:
        archives = FakeArchives({"공지": "기록1", "잡담": "기록2"})
        batch, store, _rec = self._batch(tmp_path, archives)
        batch.run(DAY)

        archives._data = {"공지": "기록1"}
        archives.unreadable = {"잡담"}
        self.clock.until_next_retry()
        batch.run(DAY)
        assert set(store.latest().value().channel_knowledge) == {"공지", "잡담"}

    def test_read_failure_keeps_retry_interval(self, tmp_path: Path) -> None:
        """Ignoring the interval would burn the attempt cap on every re-send pass while the file is unchanged."""
        archives = FakeArchives({"공지": "기록1"})
        archives.unreadable = {"잡담"}
        rec = Recorder(result=False)
        self.clock = mutable_clock(datetime(2026, 9, 14, 10, 0, tzinfo=UTC))
        batch, _store, _rec = make_batch(
            tmp_path, archives=archives, analyzer=FakeAnalyzer(), clock=self.clock, notify=rec)
        for _ in range(5):
            batch.run(DAY)
        progress = ProgressStore(tmp_path / "progress").load(DAY)
        assert progress.failures["잡담"].attempts == 1


def _entry(question: str, stamp: str = "10:00") -> str:
    return (
        f"\n## {stamp} KST · 성공\n\n- 질문자 : U1\n- 스레드 : 1.1\n- 소요 : 1.0초, 1턴\n\n"
        f"### 질문\n\n{question}\n\n### 응답\n\n알겠습니다\n"
    )


class FakeDayArchives:
    def __init__(self, days: Mapping[str, Mapping[str, str]]) -> None:
        self.days = {day: dict(texts) for day, texts in days.items()}
        self.unreadable_days: dict[str, set[str]] = {}

    def read_day(self, day: str) -> DayArchives:
        return DayArchives(
            texts=self.days.get(day, {}),
            unreadable=frozenset(self.unreadable_days.get(day, ())),
        )


def _gated(tmp_path: Path, archives: FakeDayArchives, *, min_entries: int = 3, max_days: int = 7, **kw):
    carry = CarryStore(tmp_path / "carry.json")
    analyzer = kw.pop("analyzer", None) or FakeAnalyzer()
    batch, store, rec = make_batch(
        tmp_path, archives=archives, analyzer=analyzer, carry=carry,  # type: ignore[arg-type]
        gate=LearningGate(GatePolicy(min_entries=min_entries, max_defer_days=max_days)), **kw,
    )
    return batch, store, rec, carry, analyzer


class TestAnalysisGate:
    def test_carries_over_without_analysis_when_records_are_few(self, tmp_path: Path, caplog) -> None:
        archives = FakeDayArchives({"2026-09-14": {"공지": _entry("안녕") + _entry("시각")}})
        batch, _store, rec, carry, analyzer = _gated(tmp_path, archives)

        with caplog.at_level("INFO"):
            report = batch.run("2026-09-14")

        assert analyzer.calls == []
        assert report.ran is False
        assert "이월" in report.reason and "공지" in report.reason
        assert carry.load() == {"공지": ("2026-09-14",)}
        assert rec.calls == []
        assert not (tmp_path / "proposals" / "2026-09-14.json").exists()
        assert "공지" in caplog.text and "누적 2건" in caplog.text

    def test_skipped_day_is_also_treated_as_finished_day(self, tmp_path: Path) -> None:
        archives = FakeDayArchives({"2026-09-14": {"공지": _entry("안녕")}})
        batch, store, _rec, _carry, analyzer = _gated(tmp_path, archives)
        batch.run("2026-09-14")
        assert store.is_done("2026-09-14")
        batch.run("2026-09-14")
        assert analyzer.calls == []

    def test_accumulated_amount_over_baseline_is_analyzed_bundled_with_carryover(self, tmp_path: Path) -> None:
        archives = FakeDayArchives({
            "2026-09-13": {"공지": _entry("첫째 날 질문")},
            "2026-09-14": {"공지": _entry("둘째 날 질문 하나") + _entry("둘째 날 질문 둘")},
        })
        batch, _store, _rec, carry, analyzer = _gated(tmp_path, archives)
        batch.run("2026-09-13")
        assert analyzer.calls == []

        report = batch.run("2026-09-14")

        assert analyzer.calls == ["공지"]
        assert "첫째 날 질문" in analyzer.texts[0] and "둘째 날 질문 둘" in analyzer.texts[0]
        assert "2026-09-13" in analyzer.texts[0]
        assert report.ran is True
        assert carry.load() == {}

    def test_with_a_correction_signal_even_one_item_is_analyzed(self, tmp_path: Path) -> None:
        archives = FakeDayArchives({"2026-09-14": {"공지": _entry("아니다. 그건 틀렸다")}})
        batch, _store, _rec, carry, analyzer = _gated(tmp_path, archives)
        report = batch.run("2026-09-14")
        assert analyzer.calls == ["공지"]
        assert report.ran is True
        assert carry.load() == {}

    def test_analyzes_after_max_interval_even_without_that_day_records(self, tmp_path: Path) -> None:
        archives = FakeDayArchives({"2026-09-07": {"공지": _entry("한 건")}})
        batch, _store, _rec, carry, analyzer = _gated(tmp_path, archives, max_days=7)
        batch.run("2026-09-07")
        assert carry.load() == {"공지": ("2026-09-07",)}

        before = batch.run("2026-09-13")
        assert analyzer.calls == []
        assert before.reason == "응답 기록이 없다"

        report = batch.run("2026-09-14")

        assert analyzer.calls == ["공지"]
        assert "한 건" in analyzer.texts[0]
        assert report.ran is True
        assert carry.load() == {}

    def test_does_not_delete_carryover_if_analysis_fails(self, tmp_path: Path) -> None:
        archives = FakeDayArchives({
            "2026-09-13": {"공지": _entry("첫째 날")},
            "2026-09-14": {"공지": _entry("가") + _entry("나")},
        })
        failing = FakeAnalyzer(fail_reason="엔진 실패")
        clock = mutable_clock(datetime(2026, 9, 14, 23, 0, tzinfo=UTC))
        batch, _store, _rec, carry, analyzer = _gated(
            tmp_path, archives, analyzer=failing, clock=clock,
        )
        batch.run("2026-09-13")
        batch.run("2026-09-14")
        assert carry.load() == {"공지": ("2026-09-13",)}

        failing._fail_reason = None
        clock.until_next_retry()
        batch.run("2026-09-14")

        assert carry.load() == {}
        assert "첫째 날" in analyzer.texts[-1]

    def test_does_not_analyze_and_keeps_carryover_when_carryover_unreadable(self, tmp_path: Path) -> None:
        archives = FakeDayArchives({
            "2026-09-13": {"공지": _entry("첫째 날")},
            "2026-09-14": {"공지": _entry("가") + _entry("나")},
        })
        batch, _store, _rec, carry, analyzer = _gated(tmp_path, archives)
        batch.run("2026-09-13")
        archives.unreadable_days["2026-09-13"] = {"공지"}
        archives.days["2026-09-13"] = {}

        report = batch.run("2026-09-14")

        assert analyzer.calls == []
        assert "읽지 못" in report.reason
        assert carry.load() == {"공지": ("2026-09-13", "2026-09-14")}

    def test_judges_each_channel_separately(self, tmp_path: Path) -> None:
        archives = FakeDayArchives({"2026-09-14": {
            "공지": _entry("가"),
            "잡담": _entry("a") + _entry("b") + _entry("c"),
        }})
        batch, _store, _rec, carry, analyzer = _gated(tmp_path, archives)
        report = batch.run("2026-09-14")
        assert analyzer.calls == ["잡담"]
        assert carry.load() == {"공지": ("2026-09-14",)}
        assert report.ran is True

    def test_analyzes_even_with_few_records_when_no_gate(self, tmp_path: Path) -> None:
        analyzer = FakeAnalyzer()
        batch, _store, _rec = make_batch(
            tmp_path, archives=FakeDayArchives({"2026-09-14": {"공지": _entry("한 건")}}),  # type: ignore[arg-type]
            analyzer=analyzer,
        )
        assert batch.run("2026-09-14").ran is True
        assert analyzer.calls == ["공지"]
