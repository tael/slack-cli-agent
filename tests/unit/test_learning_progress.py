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


def 실패(channel: str, kind: FailureKind = FailureKind.ENGINE_FAILED, attempts: int = 1) -> ChannelFailure:
    return ChannelFailure(channel=channel, kind=kind, detail="사유", attempts=attempts)


class Test다음_순회_대상:
    def test_끝난_채널은_다시_안_돈다(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()})
        assert progress.pending(["공지", "잡담"], NOW) == ("잡담",)

    def test_뽑을_것이_없어도_분석에_성공했으면_끝난_것이다(self) -> None:
        """Retrying because the items are empty gets the same answer back on every pass."""
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult(note="배울 게 없다")})
        assert progress.pending(["공지"], NOW) == ()

    def test_실패한_채널은_다시_돈다(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": 실패("잡담")})
        assert progress.pending(["공지", "잡담"], NOW) == ("공지", "잡담")

    def test_시도_상한을_넘긴_일반_실패는_더_안_돈다(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": 실패("잡담", attempts=MAX_ATTEMPTS)})
        assert progress.pending(["잡담"], NOW) == ()

    def test_한도_소진은_상한을_넘어도_계속_돈다(self) -> None:
        """Approving the switch is what clears it, so giving up makes the approval meaningless."""
        progress = DayProgress(
            day=DAY, failures={"잡담": 실패("잡담", FailureKind.USAGE_LIMIT, attempts=MAX_ATTEMPTS + 5)})
        assert progress.pending(["잡담"], NOW) == ("잡담",)


class Test완료_판정:
    def test_전부_성공하면_끝난_것이다(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()}).with_reported()
        assert progress.settled is True

    def test_재시도가_남아_있으면_안_끝났다(self) -> None:
        assert DayProgress(day=DAY, failures={"잡담": 실패("잡담")}).settled is False

    def test_포기한_실패만_남으면_끝난_것이다(self) -> None:
        """Left incomplete forever, that day keeps coming up as a candidate."""
        progress = DayProgress(day=DAY, failures={"잡담": 실패("잡담", attempts=MAX_ATTEMPTS)})
        assert progress.with_reported().settled is True


class Test알리지_못한_날은_안_끝났다:
    def test_아직_안_알린_결과가_있으면_안_끝났다(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()})
        assert progress.settled is False

    def test_알리고_나면_끝난_것이다(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()}).with_reported()
        assert progress.settled is True

    def test_포기한_실패도_알려야_끝난_것이다(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": 실패("잡담", attempts=MAX_ATTEMPTS)})
        assert progress.settled is False
        assert progress.with_reported().settled is True


class Test한_순회_결과를_합친다:
    def test_성공은_쌓이고_그_채널_실패는_지워진다(self) -> None:
        before = DayProgress(day=DAY, failures={"잡담": 실패("잡담")})
        after = before.with_round({"잡담": ChannelAnalysisResult(corrections=("고침",))}, (), NOW)
        assert after.failures == {}
        assert after.completed["잡담"].corrections == ("고침",)

    def test_같은_채널이_또_실패하면_시도_횟수가_는다(self) -> None:
        before = DayProgress(day=DAY, failures={"잡담": 실패("잡담", attempts=2)})
        after = before.with_round({}, (실패("잡담"),), NOW)
        assert after.failures["잡담"].attempts == 3

    def test_앞_순회의_성공은_안_지워진다(self) -> None:
        before = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult(corrections=("앞",))})
        after = before.with_round({"잡담": ChannelAnalysisResult()}, (), NOW)
        assert set(after.completed) == {"공지", "잡담"}


class Test한도_소진은_일반_실패_횟수를_안_깎는다:
    def test_한도_소진_뒤_일반_실패_둘은_아직_안_포기한다(self) -> None:
        progress = DayProgress(day=DAY).with_round({}, (실패("잡담", FailureKind.USAGE_LIMIT),), NOW)
        for _ in range(2):
            progress = progress.with_round({}, (실패("잡담"),), NOW)
        assert progress.failures["잡담"].retryable is True

    def test_일반_실패만_상한에_닿으면_포기한다(self) -> None:
        progress = DayProgress(day=DAY)
        for _ in range(MAX_ATTEMPTS):
            progress = progress.with_round({}, (실패("잡담"),), NOW)
        assert progress.failures["잡담"].retryable is False


class Test기록에서_사라진_채널:
    def test_그_채널의_실패는_정리된다(self) -> None:
        """A channel whose records to analyze are gone, left incomplete, means the day never finishes."""
        progress = DayProgress(day=DAY, failures={"잡담": 실패("잡담")})
        assert progress.restricted_to(["공지"]).failures == {}

    def test_남아_있는_채널의_실패는_그대로다(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": 실패("잡담")})
        assert set(progress.restricted_to(["잡담"]).failures) == {"잡담"}


class Test같은_실패를_되풀이_안_알린다:
    def test_아직_안_알린_실패가_있으면_알릴_것이_있다(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": 실패("잡담")})
        assert progress.unnotified_failures() == (실패("잡담"),)

    def test_이미_알린_같은_사유는_다시_안_알린다(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": 실패("잡담")})
        assert progress.with_reported().unnotified_failures() == ()

    def test_사유가_바뀌면_다시_알린다(self) -> None:
        progress = DayProgress(day=DAY, failures={"잡담": 실패("잡담")}).with_reported()
        바뀜 = progress.with_round({}, (실패("잡담", FailureKind.USAGE_LIMIT),), NOW)
        assert 바뀜.unnotified_failures()[0].kind is FailureKind.USAGE_LIMIT


class Test파일로_남는다:
    def test_저장한_것이_그대로_돌아온다(self, tmp_path: Path) -> None:
        store = ProgressStore(tmp_path / "progress")
        progress = DayProgress(
            day=DAY,
            completed={"공지": ChannelAnalysisResult(channel_facts=("사실",), note="메모")},
            failures={"잡담": 실패("잡담", FailureKind.USAGE_LIMIT, attempts=2)},
        ).with_reported()
        store.save(progress)

        읽음 = store.load(DAY)
        assert 읽음.completed["공지"].channel_facts == ("사실",)
        assert 읽음.completed["공지"].note == "메모"
        assert 읽음.failures["잡담"].kind is FailureKind.USAGE_LIMIT
        assert 읽음.failures["잡담"].attempts == 2
        assert 읽음.unnotified_failures() == ()

    def test_시도_횟수_0이_재시작에서_1이_되지_않는다(self, tmp_path: Path) -> None:
        """A zero attempt count must not be read as missing and become 1 after a restart."""
        store = ProgressStore(tmp_path / "progress")
        store.save(DayProgress(day=DAY).with_round({}, (실패("잡담", FailureKind.USAGE_LIMIT),), NOW))
        assert store.load(DAY).failures["잡담"].attempts == 0

    def test_미완료로_남은_날을_찾을_수_있다(self, tmp_path: Path) -> None:
        store = ProgressStore(tmp_path / "progress")
        store.save(DayProgress(day="2026-09-14", failures={"잡담": 실패("잡담")}))
        store.save(DayProgress(day="2026-09-15", completed={"공지": ChannelAnalysisResult()}).with_reported())
        assert store.unsettled_days() == ("2026-09-14",)

    def test_진행_기록이_없으면_미완료도_없다(self, tmp_path: Path) -> None:
        assert ProgressStore(tmp_path / "progress").unsettled_days() == ()

    def test_기록이_없는_날은_빈_상태다(self, tmp_path: Path) -> None:
        progress = ProgressStore(tmp_path / "progress").load(DAY)
        assert progress.day == DAY
        assert progress.completed == {}
        assert progress.failures == {}

    def test_깨진_파일은_빈_상태로_읽는다(self, tmp_path: Path) -> None:
        """Being unable to read progress is no reason to throw away that day's learning wholesale."""
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text("{깨짐", encoding="utf-8")
        assert ProgressStore(directory).load(DAY).completed == {}

    def test_깨진_파일이_있는_날을_끝난_것으로_보지_않는다(self, tmp_path: Path) -> None:
        """An unreadable file must not look like an empty state; the worst case is re-analysis."""
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text("{깨짐", encoding="utf-8")
        store = ProgressStore(directory)
        assert store.load(DAY).settled is False
        assert store.unsettled_days() == (DAY,)

    def test_값이_깨진_파일도_예외를_안_낸다(self, tmp_path: Path) -> None:
        """Valid JSON syntax with odd values raises and stops the batch tick."""
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(
            '{"failures": {"잡담": {"kind": "없는종류", "attempts": "숫자아님"}}}', encoding="utf-8")
        assert ProgressStore(directory).load(DAY).settled is False


class Test사유_종류:
    @pytest.mark.parametrize("kind", list(FailureKind))
    def test_사유마다_사람이_읽을_문구가_있다(self, kind: FailureKind) -> None:
        """Adding a kind without wording sends the raw code name out in the notification."""
        assert kind.description


class Test재시도_간격:
    def test_재시도_시각_전에는_후보가_아니다(self) -> None:
        progress = DayProgress(day=DAY).with_round({}, (실패("잡담", FailureKind.USAGE_LIMIT),), NOW)
        assert progress.pending(["잡담"], NOW + timedelta(minutes=1)) == ()

    def test_재시도_시각이_지나면_다시_후보다(self) -> None:
        progress = DayProgress(day=DAY).with_round({}, (실패("잡담", FailureKind.USAGE_LIMIT),), NOW)
        늦게 = NOW + FailureKind.USAGE_LIMIT.retry_delay + timedelta(seconds=1)
        assert progress.pending(["잡담"], 늦게) == ("잡담",)

    def test_한_번도_안_돈_채널은_바로_후보다(self) -> None:
        assert DayProgress(day=DAY).pending(["잡담"], NOW) == ("잡담",)

    def test_기다리는_중이어도_그날이_끝난_것은_아니다(self) -> None:
        progress = DayProgress(day=DAY).with_round({}, (실패("잡담", FailureKind.USAGE_LIMIT),), NOW)
        assert progress.settled is False

class Test깨진_파일은_계약_전체로_판정한다:
    def 쓰기(self, tmp_path: Path, payload: str) -> ProgressStore:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(payload, encoding="utf-8")
        return ProgressStore(directory)

    def test_재시도_시각_형식이_깨지면_못_읽은_것이다(self, tmp_path: Path) -> None:
        """Without filtering on read, pending raises ValueError and stops the batch."""
        store = self.쓰기(tmp_path, '{"completed": {}, "notified": [], "announced": [], "failures": '
                          '{"잡담": {"kind": "usage_limit", "detail": "", "attempts": 0,'
                          ' "next_retry_at": "시각아님"}}}')
        assert store.load(DAY).readable is False
        assert store.load(DAY).pending(["잡담"], NOW) == ("잡담",)

    def test_시간대_없는_재시도_시각도_못_읽은_것이다(self, tmp_path: Path) -> None:
        """Comparing naive and aware datetimes raises TypeError."""
        store = self.쓰기(tmp_path, '{"completed": {}, "notified": [], "announced": [], "failures": '
                          '{"잡담": {"kind": "usage_limit", "detail": "", "attempts": 0,'
                          ' "next_retry_at": "2026-09-14T10:00:00"}}}')
        assert store.load(DAY).readable is False

    def test_필수_항목이_없으면_못_읽은_것이다(self, tmp_path: Path) -> None:
        assert self.쓰기(tmp_path, "{}").load(DAY).readable is False

    def test_항목_형식이_다르면_못_읽은_것이다(self, tmp_path: Path) -> None:
        store = self.쓰기(tmp_path, '{"completed": [], "failures": {}, "notified": [], "announced": []}')
        assert store.load(DAY).readable is False

    def test_분석_결과_형식이_다르면_못_읽은_것이다(self, tmp_path: Path) -> None:
        store = self.쓰기(tmp_path, '{"completed": {"공지": {"writing_style": "목록아님",'
                          ' "channel_facts": [], "corrections": [], "note": ""}},'
                          ' "failures": {}, "notified": [], "announced": []}')
        assert store.load(DAY).readable is False


class Test대기_중인_날:
    def test_재시도_시각_전이면_대기_중이다(self) -> None:
        progress = DayProgress(day=DAY).with_round(
            {}, (실패("잡담", FailureKind.USAGE_LIMIT),), NOW).with_reported()
        assert progress.waiting(NOW + timedelta(minutes=1)) is True

    def test_재시도_시각이_지나면_대기가_아니다(self) -> None:
        progress = DayProgress(day=DAY).with_round(
            {}, (실패("잡담", FailureKind.USAGE_LIMIT),), NOW).with_reported()
        늦게 = NOW + FailureKind.USAGE_LIMIT.retry_delay + timedelta(seconds=1)
        assert progress.waiting(늦게) is False

    def test_기록이_없으면_대기가_아니다(self) -> None:
        assert DayProgress(day=DAY).waiting(NOW) is False

    def test_포기한_실패만_있으면_대기가_아니다(self) -> None:
        progress = DayProgress(
            day=DAY, failures={"잡담": 실패("잡담", attempts=MAX_ATTEMPTS)}).with_reported()
        assert progress.waiting(NOW) is False

    def test_안_알린_실패가_있으면_대기가_아니다(self) -> None:
        """A day with unnotified failures is not waiting, or the notify retry slips by the analysis retry interval."""
        progress = DayProgress(day=DAY).with_round({}, (실패("잡담", FailureKind.USAGE_LIMIT),), NOW)
        assert progress.waiting(NOW + timedelta(minutes=1)) is False

    def test_알리고_나면_다시_대기다(self) -> None:
        progress = DayProgress(day=DAY).with_round(
            {}, (실패("잡담", FailureKind.USAGE_LIMIT),), NOW).with_reported()
        assert progress.waiting(NOW + timedelta(minutes=1)) is True

    def test_못_읽은_날은_대기가_아니다(self, tmp_path: Path) -> None:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text("{깨짐", encoding="utf-8")
        assert ProgressStore(directory).is_waiting(DAY, NOW) is False

class Test값_타입도_계약이다:
    def 실패파일(self, tmp_path: Path, 항목: str) -> ProgressStore:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(
            '{"completed": {}, "notified": [], "announced": [], "failures": {"잡담": ' + 항목 + "}}", encoding="utf-8")
        return ProgressStore(directory)

    def test_시도_횟수가_음수면_못_읽은_것이다(self, tmp_path: Path) -> None:
        store = self.실패파일(
            tmp_path, '{"kind": "engine_failed", "detail": "", "attempts": -100, "next_retry_at": ""}')
        assert store.load(DAY).readable is False

    def test_시도_횟수가_정수가_아니면_못_읽은_것이다(self, tmp_path: Path) -> None:
        store = self.실패파일(
            tmp_path, '{"kind": "engine_failed", "detail": "", "attempts": "2", "next_retry_at": ""}')
        assert store.load(DAY).readable is False

    def test_사유_설명이_문자열이_아니면_못_읽은_것이다(self, tmp_path: Path) -> None:
        store = self.실패파일(
            tmp_path, '{"kind": "engine_failed", "detail": 3, "attempts": 1, "next_retry_at": ""}')
        assert store.load(DAY).readable is False

    def test_재시도_시각이_문자열이_아니면_못_읽은_것이다(self, tmp_path: Path) -> None:
        store = self.실패파일(
            tmp_path, '{"kind": "engine_failed", "detail": "", "attempts": 1, "next_retry_at": false}')
        assert store.load(DAY).readable is False

    def test_알림_기록_원소가_문자열이_아니면_못_읽은_것이다(self, tmp_path: Path) -> None:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(
            '{"completed": {}, "failures": {}, "notified": [1], "announced": []}', encoding="utf-8")
        assert ProgressStore(directory).load(DAY).readable is False

    def test_분석_결과_원소가_문자열이_아니면_못_읽은_것이다(self, tmp_path: Path) -> None:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(
            '{"completed": {"공지": {"writing_style": [1], "channel_facts": [],'
            ' "corrections": [], "note": ""}}, "failures": {}, "notified": [], "announced": []}', encoding="utf-8")
        assert ProgressStore(directory).load(DAY).readable is False

    def test_메모가_문자열이_아니면_못_읽은_것이다(self, tmp_path: Path) -> None:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(
            '{"completed": {"공지": {"writing_style": [], "channel_facts": [],'
            ' "corrections": [], "note": 5}}, "failures": {}, "notified": [], "announced": []}', encoding="utf-8")
        assert ProgressStore(directory).load(DAY).readable is False

class Test모순된_상태는_읽기_실패다:
    def test_한_채널이_완료와_실패에_함께_있으면_못_읽은_것이다(self, tmp_path: Path) -> None:
        directory = tmp_path / "progress"
        directory.mkdir(parents=True)
        (directory / f"{DAY}.progress.json").write_text(
            '{"completed": {"잡담": {"writing_style": [], "channel_facts": [],'
            ' "corrections": [], "note": ""}},'
            ' "failures": {"잡담": {"kind": "engine_failed", "detail": "",'
            ' "attempts": 1, "next_retry_at": ""}}, "notified": [], "announced": []}', encoding="utf-8")
        assert ProgressStore(directory).load(DAY).readable is False

class Test알린_분석_결과를_기록한다:
    def test_아직_안_알린_결과가_나온다(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()})
        assert set(progress.unannounced_results()) == {"공지"}

    def test_알린_결과는_다시_안_나온다(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()}).with_reported()
        assert progress.unannounced_results() == {}

    def test_알린_뒤_새로_끝난_채널만_나온다(self) -> None:
        progress = DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()}).with_reported()
        나중 = progress.with_round({"잡담": ChannelAnalysisResult()}, (), NOW)
        assert set(나중.unannounced_results()) == {"잡담"}

    def test_기록은_파일로_남는다(self, tmp_path: Path) -> None:
        store = ProgressStore(tmp_path / "progress")
        store.save(DayProgress(day=DAY, completed={"공지": ChannelAnalysisResult()}).with_reported())
        assert store.load(DAY).unannounced_results() == {}
