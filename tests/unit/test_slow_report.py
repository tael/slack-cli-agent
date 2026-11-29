"""Tests for slow request time breakdown, elapsed diagnosis, and report delivery."""

from __future__ import annotations

import logging
from dataclasses import fields
from typing import Any, ClassVar

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import Usage
from slack_cli_agent.engine.transcript import SessionTranscriptReader, TranscriptEvent
from slack_cli_agent.observability.slow_report import (
    ElapsedDiagnostician,
    SessionContext,
    SessionContextCalculator,
    SlowReportFormatter,
    SlowRequestMeta,
    SlowRequestReporter,
    TimeBreakdown,
    TimeBreakdownCalculator,
    UsageRowBuilder,
)


class FakeTranscriptReader(SessionTranscriptReader):
    def __init__(self, events: list[TranscriptEvent] | None = None, broken: bool = False) -> None:
        self._events = events or []
        self._broken = broken

    def read(self, session_id: str) -> list[TranscriptEvent]:
        if self._broken:
            return []
        return list(self._events)


def make_settings(**overrides) -> RuntimeSettings:
    return RuntimeSettings(**overrides)


class Test도구실행구간계산:
    def test_tool_use_다음_tool_result까지가_도구실행이다(self) -> None:
        events = [
            TranscriptEvent(ts=0.0, role="assistant", kind="tool_use", brief="Bash ls", output_tokens=None),
            TranscriptEvent(ts=5.0, role="user", kind="tool_result", brief="", output_tokens=None),
        ]
        reader = FakeTranscriptReader(events)
        calc = TimeBreakdownCalculator(assumed_tokens_per_sec=40)
        result = calc.compute(reader, "s1")
        assert result is not None
        assert result.tool_sec == 5.0
        assert result.think_sec == 0.0
        assert result.wait_sec == 0.0
        assert result.start_ts == 0.0
        assert result.end_ts == 5.0

    def test_병렬_호출의_늦게_온_결과까지_도구실행이다(self) -> None:
        events = [
            TranscriptEvent(ts=0.0, role="assistant", kind="tool_use", brief="Agent a", output_tokens=None),
            TranscriptEvent(ts=4.6, role="assistant", kind="tool_use", brief="Agent b", output_tokens=None),
            TranscriptEvent(ts=62.5, role="user", kind="tool_result", brief="", output_tokens=None),
            TranscriptEvent(ts=727.2, role="user", kind="tool_result", brief="", output_tokens=None),
        ]
        result = TimeBreakdownCalculator(assumed_tokens_per_sec=40).compute(FakeTranscriptReader(events), "s1")
        assert result is not None
        assert abs(result.tool_sec - 722.6) < 1e-6


class Test사고와단순대기구분:
    def test_토큰수만큼_사고시간으로_잡고_나머지는_단순대기다(self) -> None:
        events = [
            TranscriptEvent(ts=0.0, role="user", kind="tool_result", brief="", output_tokens=None),
            TranscriptEvent(ts=10.0, role="assistant", kind="text", brief="", output_tokens=40),
        ]
        reader = FakeTranscriptReader(events)
        calc = TimeBreakdownCalculator(assumed_tokens_per_sec=40)
        result = calc.compute(reader, "s1")
        assert result is not None
        assert result.think_sec == 1.0
        assert result.wait_sec == 9.0

    def test_토큰수를_모르면_전부_단순대기다(self) -> None:
        events = [
            TranscriptEvent(ts=0.0, role="user", kind="tool_result", brief="", output_tokens=None),
            TranscriptEvent(ts=7.0, role="assistant", kind="text", brief="", output_tokens=None),
        ]
        reader = FakeTranscriptReader(events)
        calc = TimeBreakdownCalculator(assumed_tokens_per_sec=40)
        result = calc.compute(reader, "s1")
        assert result is not None
        assert result.think_sec == 0.0
        assert result.wait_sec == 7.0


class TestSinceTs로_이전요청_제외:
    def test_since_ts_이전_이벤트를_끊어야_이번_요청_구간만_남는다(self) -> None:
        earlier_events = [
            TranscriptEvent(ts=0.0, role="user", kind=None, brief="", output_tokens=None),
            TranscriptEvent(ts=100.0, role="assistant", kind="text", brief="", output_tokens=None),
            TranscriptEvent(ts=511.8, role="user", kind=None, brief="", output_tokens=None),
        ]
        this_request_start = 511.8
        this_request_events = [
            TranscriptEvent(ts=this_request_start, role="user", kind=None, brief="", output_tokens=None),
            TranscriptEvent(ts=920.8, role="assistant", kind="text", brief="", output_tokens=None),
        ]
        events = earlier_events + this_request_events[1:]
        reader = FakeTranscriptReader(events)
        calc = TimeBreakdownCalculator(assumed_tokens_per_sec=40)

        without_since = calc.compute(reader, "s1")
        assert without_since is not None
        assert round(without_since.end_ts - without_since.start_ts, 1) == 920.8

        with_since = calc.compute(reader, "s1", since_ts=this_request_start)
        assert with_since is not None
        assert round(with_since.end_ts - with_since.start_ts, 1) == 409.0


class Test세션기록없거나깨짐:
    def test_이벤트가_없으면_None이다(self) -> None:
        reader = FakeTranscriptReader([])
        calc = TimeBreakdownCalculator(assumed_tokens_per_sec=40)
        assert calc.compute(reader, "없는세션") is None

    def test_이벤트가_하나뿐이면_None이다(self) -> None:
        events = [TranscriptEvent(ts=0.0, role="user", kind=None, brief="", output_tokens=None)]
        reader = FakeTranscriptReader(events)
        calc = TimeBreakdownCalculator(assumed_tokens_per_sec=40)
        assert calc.compute(reader, "s1") is None

    def test_파서가_예외_없이_빈값을_주면_계산도_예외없이_None이다(self) -> None:
        reader = FakeTranscriptReader(broken=True)
        calc = TimeBreakdownCalculator(assumed_tokens_per_sec=40)
        assert calc.compute(reader, "s1") is None


class TestElapsedDiagnostician:
    def test_monotonic값이_없으면_판단불가다(self) -> None:
        diag = ElapsedDiagnostician(sleep_gap_suspect_sec=30)
        result = diag.diagnose(elapsed=100.0, mono_elapsed=None)
        assert "판단 불가" in result.diagnosis

    def test_공백이_기준을_넘으면_공백의심이다(self) -> None:
        diag = ElapsedDiagnostician(sleep_gap_suspect_sec=30)
        result = diag.diagnose(elapsed=2580.0, mono_elapsed=42.0)
        assert "공백" in result.diagnosis
        assert "42" in result.elapsed_desc

    def test_공백이_기준_미만이면_실제_처리다(self) -> None:
        diag = ElapsedDiagnostician(sleep_gap_suspect_sec=30)
        result = diag.diagnose(elapsed=100.0, mono_elapsed=95.0)
        assert result.diagnosis == "실제 처리에 시간이 걸렸습니다"


class TestSlowReportFormatter:
    def test_요약에_근사_표기가_들어간다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=10.0, tool_sec=2.0, think_sec=3.0, wait_sec=5.0, top_gaps=(),
        )
        meta = SlowRequestMeta(
            elapsed_wall=800.0, mono_elapsed=790.0, started=0.0, model="claude-x",
            model_actual=None, effort="high", num_turns=3, reason=None,
            session_id="세션1", resume=True, channel="C1", channel_name="테스트채널", text="원문",
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        summary, detail = formatter.format(meta, diagnosis, breakdown)
        assert "근사" in detail
        assert "세션1" in detail or "세션1"[:8] in detail
        assert "800" in summary

    def test_요청_행에서_슬랙_표기를_푼다(self) -> None:
        """Slack sends escaped text; posting it raw shows the escapes and double-wraps rendered links."""
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        meta = SlowRequestMeta(
            elapsed_wall=800.0, mono_elapsed=790.0, started=0.0, model="claude-x",
            model_actual=None, effort="high", num_turns=3, reason=None,
            session_id="세션1", resume=True, channel="C1", channel_name="테스트채널",
            text="&lt;태그&gt; 와 <https://y.com|라벨> 을 &amp; 로",
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        summary, _ = formatter.format(meta, diagnosis, None)
        assert "태그 와 라벨 을 & 로" in summary
        assert "&lt;" not in summary
        assert "https://y.com" not in summary

    def test_요청_행은_푼_뒤_이백자로_자른다(self) -> None:
        """Unescaping shrinks the text, so truncating first would apply the cap to the raw form."""
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        meta = SlowRequestMeta(
            elapsed_wall=800.0, mono_elapsed=790.0, started=0.0, model="claude-x",
            model_actual=None, effort="high", num_turns=3, reason=None,
            session_id="세션1", resume=True, channel="C1", channel_name="테스트채널",
            text="&amp;" * 300,
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        summary, _ = formatter.format(meta, diagnosis, None)
        assert "&" * 200 in summary

    def test_계산결과가_없으면_계산못했다고_적는다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        meta = SlowRequestMeta(
            elapsed_wall=900.0, mono_elapsed=None, started=None, model="claude-x",
            model_actual=None, effort="low", num_turns=None, reason="timeout",
            session_id="세션2", resume=False, channel="C1", channel_name="테스트채널", text="원문",
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(900.0, None)
        summary, detail = formatter.format(meta, diagnosis, None)
        assert "계산하지 못했습니다" in detail
        assert "900" in summary


class FakePublisher:
    def __init__(self) -> None:
        self.posts: list[tuple[str, str | None, str, bool]] = []
        self._next_ts = 1

    def post(self, channel: str, thread_ts, text: str, rich: bool) -> str | None:
        self.posts.append((channel, thread_ts, text, rich))
        ts = f"posted-{self._next_ts}"
        self._next_ts += 1
        return ts


class TestSlowRequestReporter:
    def _make_reporter(self, publisher, troubleshoot_channel="TS", events=None, owner_only=("TS",)):
        settings = make_settings(
            slow_report_sec=800,
            sleep_gap_suspect_sec=30,
            assumed_tokens_per_sec=40,
            owner_only_channels=frozenset(owner_only),
        )
        reader = FakeTranscriptReader(events or [])
        calc = TimeBreakdownCalculator(settings.assumed_tokens_per_sec)
        diagnostician = ElapsedDiagnostician(settings.sleep_gap_suspect_sec)
        formatter = SlowReportFormatter(settings.assumed_tokens_per_sec)
        return SlowRequestReporter(
            publisher=publisher, calculator=calc, diagnostician=diagnostician,
            formatter=formatter, settings=settings, troubleshoot_channel=troubleshoot_channel,
            readers=lambda engine: reader,
        )

    def _meta(self, **overrides) -> SlowRequestMeta:
        base: dict[str, Any] = {
            "elapsed_wall": 850.0, "mono_elapsed": 840.0, "started": 0.0, "model": "claude-x",
            "model_actual": None, "effort": "high", "num_turns": 5, "reason": None,
            "session_id": "s1", "resume": True, "channel": "C1", "channel_name": "테스트채널", "text": "원문",
        }
        base.update(overrides)
        return SlowRequestMeta(**base)

    def test_소유자_전용이_아닌_채널이면_아무것도_게시하지_않는다(self) -> None:
        """The report quotes the original message, so a non owner-only channel would leak it to its members."""
        publisher = FakePublisher()
        reporter = self._make_reporter(publisher, owner_only=())
        assert reporter.maybe_report(self._meta()) is None
        assert publisher.posts == []

    def test_다른_채널만_소유자_전용이어도_막는다(self) -> None:
        publisher = FakePublisher()
        reporter = self._make_reporter(publisher, owner_only=("OTHER",))
        assert reporter.maybe_report(self._meta()) is None
        assert publisher.posts == []

    def test_막혔으면_기동_시점에_경고를_남긴다(self, caplog) -> None:
        """Blocking only at post time lets a misconfiguration pass silently with no report at all."""
        with caplog.at_level(logging.WARNING):
            self._make_reporter(FakePublisher(), owner_only=())
        assert any("소유자 전용" in r.getMessage() for r in caplog.records), caplog.records

    def test_채널이_비어_있으면_경고하지_않는다(self, caplog) -> None:
        """An unset channel is a valid configuration, so warning would fire on every normal startup."""
        with caplog.at_level(logging.WARNING):
            self._make_reporter(FakePublisher(), troubleshoot_channel="", owner_only=())
        assert caplog.records == []

    def test_기준값_미만이면_보고하지_않는다(self) -> None:
        publisher = FakePublisher()
        reporter = self._make_reporter(publisher)
        result = reporter.maybe_report(self._meta(elapsed_wall=799.0))
        assert result is None
        assert publisher.posts == []

    def test_보고채널이_비어있으면_보고하지_않는다(self) -> None:
        publisher = FakePublisher()
        reporter = self._make_reporter(publisher, troubleshoot_channel="")
        result = reporter.maybe_report(self._meta())
        assert result is None
        assert publisher.posts == []

    def test_기준값_이상이고_채널이_있으면_요약과_상세를_스레드로_올린다(self) -> None:
        publisher = FakePublisher()
        events = [
            TranscriptEvent(ts=0.0, role="user", kind=None, brief="", output_tokens=None),
            TranscriptEvent(ts=850.0, role="assistant", kind="text", brief="", output_tokens=None),
        ]
        reporter = self._make_reporter(publisher, events=events)
        result = reporter.maybe_report(self._meta())
        assert result == "posted-1"
        assert len(publisher.posts) == 2
        summary_call, detail_call = publisher.posts
        assert summary_call[0] == "TS"
        assert summary_call[1] is None
        assert detail_call[1] == "posted-1"

    def test_세션기록이_없어도_예외없이_요약만_올린다(self) -> None:
        publisher = FakePublisher()
        reporter = self._make_reporter(publisher, events=[])
        result = reporter.maybe_report(self._meta(session_id="없는세션"))
        assert result == "posted-1"
        assert len(publisher.posts) == 2

    def test_게시자체가_예외를_내도_밖으로_내지않는다(self) -> None:
        class BoomPublisher:
            def post(self, *args, **kwargs):
                raise RuntimeError("슬랙 실패")

        reporter = self._make_reporter(BoomPublisher())
        result = reporter.maybe_report(self._meta())
        assert result is None


class Test재시도감지:
    """A dropped attempt leaves no event; it shows as zero cache creation with inflated cache reads."""

    def test_재시도가_있으면_그_구간의_대기를_재시도로_잡는다(self) -> None:
        events = [
            TranscriptEvent(ts=0.0, role="user", kind=None, brief="", output_tokens=None),
            TranscriptEvent(
                ts=5.0, role="assistant", kind="text", brief="", output_tokens=None,
                cache_creation_tokens=100, cache_read_tokens=50, request_id="req-1",
            ),
            TranscriptEvent(
                ts=20.0, role="assistant", kind="text", brief="", output_tokens=None,
                cache_creation_tokens=0, cache_read_tokens=200, request_id="req-2",
            ),
        ]
        reader = FakeTranscriptReader(events)
        calc = TimeBreakdownCalculator(assumed_tokens_per_sec=40)
        result = calc.compute(reader, "s1")
        assert result is not None
        # Zero cache creation with cache reads above the previous turn's total marks the retry.
        assert result.retries == {20.0: 50}
        assert result.retry_sec == 15.0
        assert result.wait_sec == 5.0
        retry_gap = next(gap for gap in result.top_gaps if gap.end_ts == 20.0)
        assert retry_gap.retry_orphan_tokens == 50

    def test_재시도가_없으면_전부_단순대기로_잡힌다(self) -> None:
        events = [
            TranscriptEvent(ts=0.0, role="user", kind=None, brief="", output_tokens=None),
            TranscriptEvent(
                ts=5.0, role="assistant", kind="text", brief="", output_tokens=None,
                cache_creation_tokens=100, cache_read_tokens=50, request_id="req-1",
            ),
            TranscriptEvent(
                ts=20.0, role="assistant", kind="text", brief="", output_tokens=None,
                cache_creation_tokens=80, cache_read_tokens=60, request_id="req-2",
            ),
        ]
        reader = FakeTranscriptReader(events)
        calc = TimeBreakdownCalculator(assumed_tokens_per_sec=40)
        result = calc.compute(reader, "s1")
        assert result is not None
        assert result.retries == {}
        assert result.retry_sec == 0.0
        assert result.wait_sec == 20.0
        assert all(gap.retry_orphan_tokens is None for gap in result.top_gaps)


class TestSlowReportFormatter재시도표시:
    def test_재시도가_있으면_전용_구획과_판정열이_나온다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        from slack_cli_agent.observability.slow_report import GapDetail

        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=20.0, tool_sec=0.0, think_sec=0.0, wait_sec=5.0,
            top_gaps=(
                GapDetail(duration_sec=15.0, start_ts=5.0, end_ts=20.0, last_tool_brief="",
                          output_tokens=None, think_sec=0.0, wait_sec=15.0, retry_orphan_tokens=50),
            ),
            retry_sec=15.0, retries={20.0: 50},
        )
        meta = SlowRequestMeta(
            elapsed_wall=800.0, mono_elapsed=790.0, started=0.0, model="claude-x",
            model_actual=None, effort="high", num_turns=3, reason=None,
            session_id="세션1", resume=True, channel="C1", channel_name="테스트채널", text="원문",
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(meta, diagnosis, breakdown)
        assert "끊겼다 다시 부른 요청" in detail
        assert "재시도" in detail

    def test_재시도가_없으면_전용_구획이_안_나온다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=20.0, tool_sec=0.0, think_sec=0.0, wait_sec=20.0, top_gaps=(),
        )
        meta = SlowRequestMeta(
            elapsed_wall=800.0, mono_elapsed=790.0, started=0.0, model="claude-x",
            model_actual=None, effort="high", num_turns=3, reason=None,
            session_id="세션1", resume=True, channel="C1", channel_name="테스트채널", text="원문",
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(meta, diagnosis, breakdown)
        assert "끊겼다 다시 부른 요청" not in detail


class Test도구_시간을_못_가르는_기록:
    """Some transcripts put a tool call and its result in one step, so 0s would read as "no tools used"."""

    def _meta(self) -> SlowRequestMeta:
        return SlowRequestMeta(
            elapsed_wall=800.0, mono_elapsed=790.0, started=0.0, model="gemini-x",
            model_actual=None, effort="medium", num_turns=1, reason=None,
            session_id="세션1", resume=False, channel="C1", channel_name="테스트채널", text="원문",
        )

    def test_못_가르면_도구_실행_줄을_안_낸다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=20.0, tool_sec=0.0, think_sec=0.0, wait_sec=20.0,
            splits_tool_time=False,
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(self._meta(), diagnosis, breakdown)

        assert "| 도구 실행 |" not in detail

    def test_못_가르면_그_사실을_적는다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=20.0, tool_sec=0.0, think_sec=0.0, wait_sec=20.0,
            splits_tool_time=False,
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(self._meta(), diagnosis, breakdown)

        assert "도구 실행과 대기를 가를 수 없습니다" in detail

    def test_가를_수_있으면_전과_같다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(start_ts=0.0, end_ts=20.0, tool_sec=5.0, think_sec=0.0, wait_sec=15.0)
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(self._meta(), diagnosis, breakdown)

        assert "| 도구 실행 |" in detail
        assert "도구 실행과 대기를 가를 수 없습니다" not in detail


class Test출력_토큰을_안_남기는_기록:
    """Some engines leave no output tokens on a step, so think time computes to 0 and all time becomes wait."""

    def _meta(self) -> SlowRequestMeta:
        return SlowRequestMeta(
            elapsed_wall=800.0, mono_elapsed=790.0, started=0.0, model="gemini-x",
            model_actual=None, effort="medium", num_turns=1, reason=None,
            session_id="세션1", resume=False, channel="C1", channel_name="테스트채널", text="원문",
        )

    def _detail(self, *, reports_output_tokens: bool = True, splits_tool_time: bool = True) -> str:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=100.0, tool_sec=0.0, think_sec=0.0, wait_sec=100.0,
            reports_output_tokens=reports_output_tokens, splits_tool_time=splits_tool_time,
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        return formatter.format(self._meta(), diagnosis, breakdown)[1]

    def test_토큰을_안_남기면_사고와_대기를_안_나눈다(self) -> None:
        detail = self._detail(reports_output_tokens=False, splits_tool_time=False)

        assert "| 출력 토큰으로 설명되는 시간 |" not in detail
        assert "| 출력 토큰으로 설명 안 되는 시간 |" not in detail
        assert "| 엔진 처리(미분리) |" in detail

    def test_토큰을_안_남기면_그_사실을_적는다(self) -> None:
        detail = self._detail(reports_output_tokens=False, splits_tool_time=False)

        assert "출력 토큰을 남기지 않아" in detail

    def test_토큰을_안_남기면_단순_대기라고_결론짓지_않는다(self) -> None:
        """All-wait is a computed artifact here, not an observation."""
        detail = self._detail(reports_output_tokens=False, splits_tool_time=False)

        assert "출력 토큰으로 설명되지 않는 구간" not in detail

    def test_토큰을_안_남기면_긴_구간에_토큰_열을_안_낸다(self) -> None:
        """A column that is always "-" only confuses the reader."""
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        from slack_cli_agent.observability.slow_report import GapDetail

        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=100.0, tool_sec=0.0, think_sec=0.0, wait_sec=100.0,
            top_gaps=(
                GapDetail(duration_sec=12.0, start_ts=0.0, end_ts=12.0, last_tool_brief="view_file",
                          output_tokens=None, think_sec=0.0, wait_sec=12.0),
            ),
            reports_output_tokens=False, splits_tool_time=False,
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(self._meta(), diagnosis, breakdown)

        assert "구간 끝 출력 토큰" not in detail
        assert "사고/대기 근사" not in detail
        # Head and row have to match: trimming only the head misaligns the table.
        assert "| 순위 | 소요 | 직전 도구 | 판정 |" in detail
        assert "| 1 | 12.0초 | view_file | - |" in detail

    def test_토큰을_남기면_긴_구간에_토큰_열이_그대로_있다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        from slack_cli_agent.observability.slow_report import GapDetail

        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=100.0, tool_sec=0.0, think_sec=80.0, wait_sec=20.0,
            top_gaps=(
                GapDetail(duration_sec=12.0, start_ts=0.0, end_ts=12.0, last_tool_brief="Bash ls",
                          output_tokens=480, think_sec=12.0, wait_sec=0.0),
            ),
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(self._meta(), diagnosis, breakdown)

        assert "| 순위 | 소요 | 직전 도구 | 구간 끝 출력 토큰 | 사고/대기 근사 | 판정 |" in detail
        assert "| 1 | 12.0초 | Bash ls | 480 | 사고 12.0초 / 대기 0.0초 | - |" in detail

    def test_토큰을_남기면_전과_같다(self) -> None:
        detail = self._detail()

        assert "| 출력 토큰으로 설명되는 시간 |" in detail
        assert "출력 토큰으로 설명되지 않는 구간" in detail
        assert "출력 토큰을 남기지 않아" not in detail


class Test능력이_다른_조합(Test출력_토큰을_안_남기는_기록):
    """The two capabilities are independent, so testing only the both-False combination misses one-sided cases."""

    def test_토큰만_없고_도구는_가르면_도구_줄이_남는다(self) -> None:
        detail = self._detail(reports_output_tokens=False, splits_tool_time=True)

        assert "| 도구 실행 |" in detail
        assert "| 엔진 처리(미분리) |" in detail

    def test_비중이_낮으면_대부분이라고_안_한다(self) -> None:
        """Calling a minority share "most of the time" would be false."""
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=100.0, tool_sec=70.0, think_sec=0.0, wait_sec=30.0,
            reports_output_tokens=False, splits_tool_time=True,
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(self._meta(), diagnosis, breakdown)

        assert "시간 대부분이 엔진 처리" not in detail
        assert "도구 실행 자체가" in detail

    def test_토큰이_없으면_근사_안내문을_안_낸다(self) -> None:
        """Saying the split was skipped and then citing a split approximation contradicts itself."""
        detail = self._detail(reports_output_tokens=False, splits_tool_time=False)

        assert "나눠 가른 근사치" not in detail

    def test_토큰이_있으면_근사_안내문을_낸다(self) -> None:
        assert "나눠 가른 근사치" in self._detail()

    def test_토큰이_없으면_긴_구간_설명이_중립이다(self) -> None:
        """Without output tokens the gap cannot be asserted to be idle wait."""
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        from slack_cli_agent.observability.slow_report import GapDetail

        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=100.0, tool_sec=0.0, think_sec=0.0, wait_sec=100.0,
            top_gaps=(
                GapDetail(duration_sec=12.0, start_ts=0.0, end_ts=12.0, last_tool_brief="view_file",
                          output_tokens=None, think_sec=0.0, wait_sec=12.0),
            ),
            reports_output_tokens=False, splits_tool_time=False,
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(self._meta(), diagnosis, breakdown)

        assert "다음 행동을 정하기까지의 대기입니다" not in detail
        assert "기록에 남은 단계 사이의 긴 구간입니다" in detail


class Test단정하지_않는다(Test출력_토큰을_안_남기는_기록):
    """Think time is output tokens over an assumed rate, so wording stronger than an estimate misleads."""

    def _cause(self, **fields: float) -> str:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        base = {"start_ts": 0.0, "end_ts": 100.0, "tool_sec": 0.0, "think_sec": 0.0, "wait_sec": 0.0}
        base.update(fields)
        breakdown = TimeBreakdown(**base)  # type: ignore[arg-type]
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        return formatter.format(self._meta(), diagnosis, breakdown)[1]

    def test_재시도가_절반_이하면_대부분이라고_안_한다(self) -> None:
        detail = self._cause(retry_sec=40.0, wait_sec=60.0)

        assert "시간 대부분이 끊겼다" not in detail
        assert "끊겼다 다시 부르느라 버린 시간이 40.0초" in detail

    def test_재시도_구간이_요청과_무관하다고_단정하지_않는다(self) -> None:
        """The verdict is inferred from cache usage, which cannot show the gap is unrelated to effort."""
        detail = self._cause(retry_sec=60.0, wait_sec=40.0)

        assert "effort 와 무관한 구간입니다" not in detail

    def test_긴_구간_설명이_직전_도구를_단정하지_않는다(self) -> None:
        """A gap right after user input, with no tool involved, also lands here."""
        from slack_cli_agent.observability.slow_report import GapDetail

        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=100.0, tool_sec=0.0, think_sec=20.0, wait_sec=80.0,
            top_gaps=(
                GapDetail(duration_sec=12.0, start_ts=0.0, end_ts=12.0, last_tool_brief="Read",
                          output_tokens=100, think_sec=2.5, wait_sec=9.5),
            ),
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(self._meta(), diagnosis, breakdown)

        assert "직전 도구를 처리한 뒤 다음 행동을 정하기까지의 대기입니다" not in detail
        assert "기록에 남은 단계 사이의 긴 구간입니다" in detail

    def test_토큰_미기록에_한쪽도_안_넘으면_세분화_불가로_끝낸다(self) -> None:
        """When neither share dominates, naming one of them as the cause would be false."""
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=100.0, tool_sec=25.0, think_sec=0.0, wait_sec=40.0,
            reports_output_tokens=False, splits_tool_time=True,
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(self._meta(), diagnosis, breakdown)

        assert "세분화할 수 없습니다" in detail
        assert "시간 대부분" not in detail


class Test비중이_백을_안_넘는다:
    """If the spans sum above the wall span, shares exceed 100 percent and the table loses credibility."""

    def test_구간_합이_더_크면_그것을_총_구간으로_쓴다(self) -> None:
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=100.0, tool_sec=60.0, think_sec=0.0, wait_sec=45.0,
        )

        assert breakdown.total_span == 105.0

    def test_총_구간이_더_크면_그대로_쓴다(self) -> None:
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=100.0, tool_sec=10.0, think_sec=0.0, wait_sec=20.0,
        )

        assert breakdown.total_span == 100.0


class Test재시도를_판정할_수_없는_기록:
    """Transcripts without cache usage leave the verdict column always "-", conflating zero with unknown."""

    def _meta(self) -> SlowRequestMeta:
        return SlowRequestMeta(
            elapsed_wall=800.0, mono_elapsed=790.0, started=0.0, model="gemini-x",
            model_actual=None, effort="medium", num_turns=1, reason=None,
            session_id="세션1", resume=False, channel="C1", channel_name="테스트채널", text="원문",
        )

    def _detail(self, *, reports_cache_usage: bool) -> str:
        from slack_cli_agent.observability.slow_report import GapDetail

        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=100.0, tool_sec=0.0, think_sec=0.0, wait_sec=100.0,
            top_gaps=(
                GapDetail(duration_sec=12.0, start_ts=0.0, end_ts=12.0, last_tool_brief="grep_search",
                          output_tokens=None, think_sec=0.0, wait_sec=12.0),
            ),
            reports_output_tokens=False, splits_tool_time=False,
            reports_cache_usage=reports_cache_usage,
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        return formatter.format(self._meta(), diagnosis, breakdown)[1]

    def test_사용량이_없으면_판정_열을_뺀다(self) -> None:
        detail = self._detail(reports_cache_usage=False)

        assert "| 판정 |" not in detail
        assert "| 직전 도구 |" in detail

    def test_사용량이_있으면_판정_열을_낸다(self) -> None:
        """Cache usage can exist even without output tokens; the two axes are independent."""
        detail = self._detail(reports_cache_usage=True)

        assert "| 판정 |" in detail

    def test_계산기가_사용량_능력을_그대로_전한다(self) -> None:
        class 사용량없는리더(SessionTranscriptReader):
            @property
            def reports_cache_usage(self) -> bool:
                return False

            def read(self, session_id: str) -> list[TranscriptEvent]:
                return [
                    TranscriptEvent(ts=0.0, role="user", kind="text", brief="", output_tokens=None),
                    TranscriptEvent(ts=10.0, role="assistant", kind="text", brief="", output_tokens=None),
                ]

        breakdown = TimeBreakdownCalculator(assumed_tokens_per_sec=40).compute(사용량없는리더(), "S1")

        assert breakdown is not None
        assert breakdown.reports_cache_usage is False


class Test계산기가_리더의_능력을_그대로_전한다:
    def test_못_가르는_리더면_표시가_따라온다(self) -> None:
        class 못가르는리더(SessionTranscriptReader):
            @property
            def splits_tool_time(self) -> bool:
                return False

            @property
            def reports_output_tokens(self) -> bool:
                return False

            def read(self, session_id: str) -> list[TranscriptEvent]:
                return [
                    TranscriptEvent(ts=0.0, role="user", kind="text", brief="", output_tokens=None),
                    TranscriptEvent(ts=10.0, role="assistant", kind="text", brief="", output_tokens=None),
                ]

        breakdown = TimeBreakdownCalculator(assumed_tokens_per_sec=40).compute(못가르는리더(), "S1")

        assert breakdown is not None
        assert breakdown.splits_tool_time is False
        assert breakdown.reports_output_tokens is False
        assert breakdown.reports_cache_usage is True


class Test엔진원문은_보고에_담기지_않는다:
    """The report leaves the asking channel, so the type itself must have no field able to carry engine stdout."""

    #: An allowlist: a newly added field name would pass a denylist unnoticed.
    허용_필드: ClassVar[frozenset[str]] = frozenset({
        "elapsed_wall", "mono_elapsed", "started", "model", "model_actual", "effort",
        "num_turns", "reason", "session_id", "resume", "channel", "channel_name",
        "text", "usage", "engine",
    })

    def test_보고_타입에_허가되지_않은_필드가_없다(self) -> None:
        assert {f.name for f in fields(SlowRequestMeta)} == self.허용_필드

class TestUsageRowBuilder:
    """Token usage is sensitive, so rows are emitted only when the report channel is owner-only."""

    def test_소유자_전용_채널이면_사용량_행이_나온다(self) -> None:
        builder = UsageRowBuilder(owner_only_channels=frozenset({"TS"}))
        usage = Usage(input_tokens=100, output_tokens=50, cache_creation_tokens=10, cache_read_tokens=20)
        rows = builder.build(usage, troubleshoot_channel="TS")
        assert len(rows) == 1
        assert rows[0][0] == "토큰"
        assert "180" in rows[0][1]

    def test_판정_불가_항목은_0으로_안_적는다(self) -> None:
        """Some engines report no cache fields; a written 0 is indistinguishable from a real zero."""
        builder = UsageRowBuilder(owner_only_channels=frozenset({"TS"}))
        usage = Usage(
            input_tokens=100, output_tokens=50,
            unavailable=frozenset({"cache_creation_tokens", "cache_read_tokens"}),
        )
        detail = builder.build(usage, troubleshoot_channel="TS")[0][1]
        assert "캐시 기록 판정 불가" in detail
        assert "캐시 읽기 판정 불가" in detail
        assert "캐시 기록 0" not in detail

    def test_판정_불가가_있으면_합계를_확정으로_안_적는다(self) -> None:
        builder = UsageRowBuilder(owner_only_channels=frozenset({"TS"}))
        usage = Usage(
            input_tokens=100, output_tokens=50, unavailable=frozenset({"cache_read_tokens"}),
        )
        detail = builder.build(usage, troubleshoot_channel="TS")[0][1]
        assert detail.startswith("150개 이상")

    def test_전부_잰_값이면_합계를_그대로_적는다(self) -> None:
        builder = UsageRowBuilder(owner_only_channels=frozenset({"TS"}))
        usage = Usage(input_tokens=100, output_tokens=50, cache_creation_tokens=10, cache_read_tokens=20)
        detail = builder.build(usage, troubleshoot_channel="TS")[0][1]
        assert detail.startswith("180개 (")

    def test_소유자_전용_채널이_아니면_아무것도_안_낸다(self) -> None:
        builder = UsageRowBuilder(owner_only_channels=frozenset({"TS"}))
        usage = Usage(input_tokens=100, output_tokens=50, cache_creation_tokens=10, cache_read_tokens=20)
        rows = builder.build(usage, troubleshoot_channel="다른채널")
        assert rows == []

    def test_소유자_전용_채널인데_사용량_기록이_없으면_사유를_낸다(self) -> None:
        builder = UsageRowBuilder(owner_only_channels=frozenset({"TS"}))
        rows = builder.build(None, troubleshoot_channel="TS")
        assert len(rows) == 1
        assert "기록 없음" in rows[0][1]


class TestSlowReportFormatter사용량행:
    def test_사용량_행이_있으면_요약에_들어간다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(start_ts=0.0, end_ts=10.0, tool_sec=0.0, think_sec=0.0, wait_sec=10.0)
        meta = SlowRequestMeta(
            elapsed_wall=800.0, mono_elapsed=790.0, started=0.0, model="claude-x",
            model_actual=None, effort="high", num_turns=None, reason=None,
            session_id="세션1", resume=True, channel="C1", channel_name="테스트채널", text="원문",
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        summary, _ = formatter.format(meta, diagnosis, breakdown, usage_rows=[("토큰", "180개")])
        assert "토큰" in summary
        assert "180개" in summary

    def test_사용량_행이_없으면_요약에_안_들어간다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(start_ts=0.0, end_ts=10.0, tool_sec=0.0, think_sec=0.0, wait_sec=10.0)
        meta = SlowRequestMeta(
            elapsed_wall=800.0, mono_elapsed=790.0, started=0.0, model="claude-x",
            model_actual=None, effort="high", num_turns=None, reason=None,
            session_id="세션1", resume=True, channel="C1", channel_name="테스트채널", text="원문",
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        summary, _ = formatter.format(meta, diagnosis, breakdown)
        assert "토큰" not in summary


class TestSessionContextCalculator:
    """Context in use is the last assistant turn's usage sum; a model missing from the table has no limit."""

    def _event(self, ts: float, role: str, **tokens: int) -> TranscriptEvent:
        return TranscriptEvent(ts=ts, role=role, kind="text", brief="", output_tokens=tokens.get("output"),
                               input_tokens=tokens.get("input"),
                               cache_creation_tokens=tokens.get("creation"),
                               cache_read_tokens=tokens.get("read"))

    def test_마지막_assistant_턴의_usage_합이_사용량이다(self) -> None:
        reader = FakeTranscriptReader([
            self._event(1.0, "assistant", input=1, output=2, creation=3, read=4),
            self._event(2.0, "assistant", input=10, output=20, creation=30, read=40),
        ])
        calculator = SessionContextCalculator(context_limit={})
        assert calculator.compute(reader, "s1").used == 100

    def test_assistant가_아닌_턴은_세지_않는다(self) -> None:
        reader = FakeTranscriptReader([
            self._event(1.0, "assistant", input=1, output=2, creation=3, read=4),
            self._event(2.0, "user", input=999),
        ])
        calculator = SessionContextCalculator(context_limit={})
        assert calculator.compute(reader, "s1").used == 10

    def test_usage가_없는_assistant_턴은_건너뛴다(self) -> None:
        reader = FakeTranscriptReader([
            self._event(1.0, "assistant", input=1, output=2, creation=3, read=4),
            self._event(2.0, "assistant"),
        ])
        calculator = SessionContextCalculator(context_limit={})
        assert calculator.compute(reader, "s1").used == 10

    def test_기록이_없으면_사용량이_None이다(self) -> None:
        reader = FakeTranscriptReader([])
        calculator = SessionContextCalculator(context_limit={})
        assert calculator.compute(reader, "s1").used is None

    def test_표에_있는_모델이면_한도를_함께_돌려준다(self) -> None:
        reader = FakeTranscriptReader([])
        calculator = SessionContextCalculator(context_limit={"m": 200000})
        assert calculator.compute(reader, "s1", model="m").limit == 200000

    def test_표에_없는_모델이면_한도가_None이다(self) -> None:
        reader = FakeTranscriptReader([])
        calculator = SessionContextCalculator(context_limit={"m": 200000})
        assert calculator.compute(reader, "s1", model="다른모델").limit is None


class TestUsageRowBuilder세션행:
    """The session row follows the same channel gate and is dropped entirely when no calculator is given."""

    def _builder(self, used: int | None, limit: int | None) -> UsageRowBuilder:
        class 고정계산기:
            def compute(
                self, reader: SessionTranscriptReader, session_id: str, model: str | None = None,
            ) -> SessionContext:
                return SessionContext(used=used, limit=limit)

        return UsageRowBuilder(owner_only_channels=frozenset({"TS"}), session_context=고정계산기())

    def test_한도를_알면_비율을_적는다(self) -> None:
        rows = self._builder(100_000, 200_000).build(
            None, "TS", reader=FakeTranscriptReader([]), session_id="s1", model="m")
        assert rows[1][0] == "세션"
        assert "100k/200k" in rows[1][1]
        assert "50퍼센트" in rows[1][1]

    def test_한도를_모르면_비율을_안_적는다(self) -> None:
        rows = self._builder(100_000, None).build(
            None, "TS", reader=FakeTranscriptReader([]), session_id="s1", model="m")
        assert "퍼센트" not in rows[1][1]
        assert "한도 미상" in rows[1][1]

    def test_사용량을_못_읽으면_사유를_적는다(self) -> None:
        rows = self._builder(None, 200_000).build(
            None, "TS", reader=FakeTranscriptReader([]), session_id="s1", model="m")
        assert "조회 실패" in rows[1][1]

    def test_소유자_전용_채널이_아니면_세션_행도_안_낸다(self) -> None:
        rows = self._builder(100_000, 200_000).build(None, "다른채널", session_id="s1", model="m")
        assert rows == []

    def test_계산기가_없으면_세션_행이_없다(self) -> None:
        builder = UsageRowBuilder(owner_only_channels=frozenset({"TS"}))
        rows = builder.build(None, "TS", reader=FakeTranscriptReader([]), session_id="s1", model="m")
        assert [row[0] for row in rows] == ["토큰"]


class TestSlowReportFormatter발생시각:
    """Without an occurrence row, comparing reports means guessing the request time from the Slack post time."""

    def _meta(self, started: float | None) -> SlowRequestMeta:
        return SlowRequestMeta(
            elapsed_wall=900.0, mono_elapsed=900.0, started=started, model="m", model_actual=None,
            effort="high", num_turns=1, reason=None, session_id="s1" * 8, resume=False,
            channel="C1", channel_name="대화방", text="요청",
        )

    def test_요청_시작_시각을_KST로_적는다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(900.0, 900.0)
        summary, _ = formatter.format(self._meta(1788480000.0), diagnosis, None)
        assert "| 발생 | 09:00:00 KST |" in summary

    def test_시작_시각이_없으면_보고_시각을_적는다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40, now=lambda: 1788480000.0)
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(900.0, 900.0)
        summary, _ = formatter.format(self._meta(None), diagnosis, None)
        assert "| 발생 | 09:00:00 KST |" in summary

    def test_발생_행이_표의_첫_줄이다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(900.0, 900.0)
        summary, _ = formatter.format(self._meta(1788480000.0), diagnosis, None)
        # rows[0] is the table head; the "|---" separator is filtered out.
        rows = [line for line in summary.splitlines() if line.startswith("| ")]
        assert rows[1].startswith("| 발생 |")


class Test턴_신호:
    """Causes the time split cannot show, read from the transcript."""

    @staticmethod
    def _reader(tmp_path, lines, timing=()):
        import json as _json

        from slack_cli_agent.engine.transcript import TimingEvent

        path = tmp_path / "s.jsonl"
        path.write_text("\n".join(_json.dumps(line, ensure_ascii=False) for line in lines))

        class Reader(FakeTranscriptReader):
            def transcript_path(self, session_id: str):
                return path

            def read_timing(self, session_id: str, since_ts=None):
                return [TimingEvent(ts=ts, kind=kind) for ts, kind in timing]

        return Reader([])

    def test_없는_작업자_위임과_검수_차단을_센다(self, tmp_path) -> None:
        from slack_cli_agent.observability.slow_report import read_turn_signals

        lines = [
            {"timestamp": "2026-11-29T06:16:10Z", "type": "user", "message": {"content": [
                {"type": "tool_result", "is_error": True,
                 "content": "Agent type 'coder' not found. Available agents: analyst, lookup"}]}},
            {"timestamp": "2026-11-29T05:00:00Z", "type": "user", "message": {"content": [
                {"type": "tool_result", "content": "Agent type 'writer' not found."}]}},
        ]
        since = 1795932900.0  # epoch of the first line's minute
        reader = self._reader(tmp_path, lines, [(since + 5, "stop_block"), (since + 9, "stop_block"),
                                                (since - 99, "stop_block")])
        signals = read_turn_signals(reader, "s", since, since + 900)
        assert signals.missing_agents == ("coder",)
        assert signals.stop_blocks == 2

    def test_개선_방안_첫머리에_신호를_적는다(self) -> None:
        from slack_cli_agent.observability.slow_report import TurnSignals

        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(start_ts=0.0, end_ts=10.0, tool_sec=2.0, think_sec=3.0, wait_sec=5.0)
        meta = SlowRequestMeta(
            elapsed_wall=800.0, mono_elapsed=790.0, started=0.0, model="claude-x",
            model_actual=None, effort="high", num_turns=3, reason=None,
            session_id="세션1", resume=True, channel="C1", channel_name="테스트채널", text="원문",
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(
            meta, diagnosis, breakdown, signals=TurnSignals(missing_agents=("coder",), stop_blocks=2),
        )
        remedies = detail.split("*개선 방안*", 1)[1]
        assert remedies.strip().startswith("- 등록되지 않은 작업자 coder")
        assert "마감 검수가 답을 2회 막아" in remedies

    def test_신호가_없으면_기존_방안만_낸다(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(start_ts=0.0, end_ts=10.0, tool_sec=2.0, think_sec=3.0, wait_sec=5.0)
        meta = SlowRequestMeta(
            elapsed_wall=800.0, mono_elapsed=790.0, started=0.0, model="claude-x",
            model_actual=None, effort="high", num_turns=3, reason=None,
            session_id="세션1", resume=True, channel="C1", channel_name="테스트채널", text="원문",
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(meta, diagnosis, breakdown)
        assert "등록되지 않은 작업자" not in detail and "마감 검수" not in detail
