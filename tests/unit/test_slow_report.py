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


class TestToolExecutionSpanCalculation:
    def test_tool_use_until_the_following_tool_result_is_tool_execution(self) -> None:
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

    def test_a_late_result_of_a_parallel_call_is_also_tool_execution(self) -> None:
        events = [
            TranscriptEvent(ts=0.0, role="assistant", kind="tool_use", brief="Agent a", output_tokens=None),
            TranscriptEvent(ts=4.6, role="assistant", kind="tool_use", brief="Agent b", output_tokens=None),
            TranscriptEvent(ts=62.5, role="user", kind="tool_result", brief="", output_tokens=None),
            TranscriptEvent(ts=727.2, role="user", kind="tool_result", brief="", output_tokens=None),
        ]
        result = TimeBreakdownCalculator(assumed_tokens_per_sec=40).compute(FakeTranscriptReader(events), "s1")
        assert result is not None
        assert abs(result.tool_sec - 722.6) < 1e-6


class TestIncidentVersusPlainWaitDistinction:
    def test_token_count_worth_counted_as_thinking_time_rest_is_plain_waiting(self) -> None:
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

    def test_unknown_token_count_means_all_plain_waiting(self) -> None:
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


class TestSinceTsExcludesEarlierRequests:
    def test_cutting_events_before_since_ts_leaves_only_this_request_interval(self) -> None:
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


class TestSessionRecordMissingOrBroken:
    def test_none_when_no_event(self) -> None:
        reader = FakeTranscriptReader([])
        calc = TimeBreakdownCalculator(assumed_tokens_per_sec=40)
        assert calc.compute(reader, "없는세션") is None

    def test_none_when_only_one_event(self) -> None:
        events = [TranscriptEvent(ts=0.0, role="user", kind=None, brief="", output_tokens=None)]
        reader = FakeTranscriptReader(events)
        calc = TimeBreakdownCalculator(assumed_tokens_per_sec=40)
        assert calc.compute(reader, "s1") is None

    def test_parser_giving_blank_value_without_exception_makes_calculation_none_too(self) -> None:
        reader = FakeTranscriptReader(broken=True)
        calc = TimeBreakdownCalculator(assumed_tokens_per_sec=40)
        assert calc.compute(reader, "s1") is None


class TestElapsedDiagnostician:
    def test_without_monotonic_value_it_is_undeterminable(self) -> None:
        diag = ElapsedDiagnostician(sleep_gap_suspect_sec=30)
        result = diag.diagnose(elapsed=100.0, mono_elapsed=None)
        assert "판단 불가" in result.diagnosis

    def test_gap_over_baseline_is_gap_suspected(self) -> None:
        diag = ElapsedDiagnostician(sleep_gap_suspect_sec=30)
        result = diag.diagnose(elapsed=2580.0, mono_elapsed=42.0)
        assert "공백" in result.diagnosis
        assert "42" in result.elapsed_desc

    def test_gap_under_baseline_is_actual_processing(self) -> None:
        diag = ElapsedDiagnostician(sleep_gap_suspect_sec=30)
        result = diag.diagnose(elapsed=100.0, mono_elapsed=95.0)
        assert result.diagnosis == "실제 처리에 시간이 걸렸습니다"


class TestSlowReportFormatter:
    def test_summary_includes_approximate_notation(self) -> None:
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

    def test_unescapes_slack_notation_in_request_row(self) -> None:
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

    def test_request_row_is_truncated_to_200_chars_after_unescaping(self) -> None:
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

    def test_writes_could_not_compute_when_no_computed_result(self) -> None:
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

    def test_posts_nothing_unless_channel_is_owner_only(self) -> None:
        """The report quotes the original message, so a non owner-only channel would leak it to its members."""
        publisher = FakePublisher()
        reporter = self._make_reporter(publisher, owner_only=())
        assert reporter.maybe_report(self._meta()) is None
        assert publisher.posts == []

    def test_blocks_even_if_only_another_channel_is_owner_only(self) -> None:
        publisher = FakePublisher()
        reporter = self._make_reporter(publisher, owner_only=("OTHER",))
        assert reporter.maybe_report(self._meta()) is None
        assert publisher.posts == []

    def test_if_blocked_a_warning_is_left_at_startup(self, caplog) -> None:
        """Blocking only at post time lets a misconfiguration pass silently with no report at all."""
        with caplog.at_level(logging.WARNING):
            self._make_reporter(FakePublisher(), owner_only=())
        assert any("소유자 전용" in r.getMessage() for r in caplog.records), caplog.records

    def test_blank_channel_gives_no_warning(self, caplog) -> None:
        """An unset channel is a valid configuration, so warning would fire on every normal startup."""
        with caplog.at_level(logging.WARNING):
            self._make_reporter(FakePublisher(), troubleshoot_channel="", owner_only=())
        assert caplog.records == []

    def test_does_not_report_below_baseline_value(self) -> None:
        publisher = FakePublisher()
        reporter = self._make_reporter(publisher)
        result = reporter.maybe_report(self._meta(elapsed_wall=799.0))
        assert result is None
        assert publisher.posts == []

    def test_if_the_report_channel_is_blank_it_does_not_report(self) -> None:
        publisher = FakePublisher()
        reporter = self._make_reporter(publisher, troubleshoot_channel="")
        result = reporter.maybe_report(self._meta())
        assert result is None
        assert publisher.posts == []

    def test_posts_summary_and_detail_to_thread_at_or_above_baseline_value_when_channel_exists(self) -> None:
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

    def test_summary_is_posted_without_exception_even_if_session_record_missing(self) -> None:
        publisher = FakePublisher()
        reporter = self._make_reporter(publisher, events=[])
        result = reporter.maybe_report(self._meta(session_id="없는세션"))
        assert result == "posted-1"
        assert len(publisher.posts) == 2

    def test_post_itself_raising_does_not_propagate_out(self) -> None:
        class BoomPublisher:
            def post(self, *args, **kwargs):
                raise RuntimeError("슬랙 실패")

        reporter = self._make_reporter(BoomPublisher())
        result = reporter.maybe_report(self._meta())
        assert result is None


class TestRetryDetection:
    """A dropped attempt leaves no event; it shows as zero cache creation with inflated cache reads."""

    def test_catches_standby_of_that_section_as_retry_when_retry_exists(self) -> None:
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

    def test_everything_caught_as_plain_standby_when_no_retry(self) -> None:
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


class TestSlowReportFormatterRetryDisplay:
    def test_dedicated_section_and_verdict_column_appear_when_retry_exists(self) -> None:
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

    def test_no_dedicated_section_when_no_retry(self) -> None:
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


class TestRecordsWhereToolTimeCannotBeSplit:
    """Some transcripts put a tool call and its result in one step, so 0s would read as "no tools used"."""

    def _meta(self) -> SlowRequestMeta:
        return SlowRequestMeta(
            elapsed_wall=800.0, mono_elapsed=790.0, started=0.0, model="gemini-x",
            model_actual=None, effort="medium", num_turns=1, reason=None,
            session_id="세션1", resume=False, channel="C1", channel_name="테스트채널", text="원문",
        )

    def test_when_it_cannot_tell_it_emits_no_tool_execution_line(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=20.0, tool_sec=0.0, think_sec=0.0, wait_sec=20.0,
            splits_tool_time=False,
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(self._meta(), diagnosis, breakdown)

        assert "| 도구 실행 |" not in detail

    def test_when_it_cannot_tell_it_states_that_fact(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=20.0, tool_sec=0.0, think_sec=0.0, wait_sec=20.0,
            splits_tool_time=False,
        )
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(self._meta(), diagnosis, breakdown)

        assert "도구 실행과 대기를 가를 수 없습니다" in detail

    def test_when_divisible_it_equals_before(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        breakdown = TimeBreakdown(start_ts=0.0, end_ts=20.0, tool_sec=5.0, think_sec=0.0, wait_sec=15.0)
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        _, detail = formatter.format(self._meta(), diagnosis, breakdown)

        assert "| 도구 실행 |" in detail
        assert "도구 실행과 대기를 가를 수 없습니다" not in detail


class Test_record_that_leaves_no_output_token:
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

    def test_not_leaving_tokens_does_not_split_thinking_and_waiting(self) -> None:
        detail = self._detail(reports_output_tokens=False, splits_tool_time=False)

        assert "| 출력 토큰으로 설명되는 시간 |" not in detail
        assert "| 출력 토큰으로 설명 안 되는 시간 |" not in detail
        assert "| 엔진 처리(미분리) |" in detail

    def test_not_leaving_tokens_states_that_fact(self) -> None:
        detail = self._detail(reports_output_tokens=False, splits_tool_time=False)

        assert "출력 토큰을 남기지 않아" in detail

    def test_not_leaving_tokens_does_not_conclude_plain_waiting(self) -> None:
        """All-wait is a computed artifact here, not an observation."""
        detail = self._detail(reports_output_tokens=False, splits_tool_time=False)

        assert "출력 토큰으로 설명되지 않는 구간" not in detail

    def test_not_leaving_tokens_omits_token_column_in_long_span(self) -> None:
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

    def test_leaving_tokens_keeps_token_column_in_long_span(self) -> None:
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

    def test_leaving_tokens_is_same_as_before(self) -> None:
        detail = self._detail()

        assert "| 출력 토큰으로 설명되는 시간 |" in detail
        assert "출력 토큰으로 설명되지 않는 구간" in detail
        assert "출력 토큰을 남기지 않아" not in detail


class TestCombinationsWithDifferentCapabilities(Test_record_that_leaves_no_output_token):
    """The two capabilities are independent, so testing only the both-False combination misses one-sided cases."""

    def test_missing_token_only_but_tools_split_leaves_tool_line(self) -> None:
        detail = self._detail(reports_output_tokens=False, splits_tool_time=True)

        assert "| 도구 실행 |" in detail
        assert "| 엔진 처리(미분리) |" in detail

    def test_low_weight_does_not_say_mostly(self) -> None:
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

    def test_no_token_does_not_emit_approximation_guidance_text(self) -> None:
        """Saying the split was skipped and then citing a split approximation contradicts itself."""
        detail = self._detail(reports_output_tokens=False, splits_tool_time=False)

        assert "나눠 가른 근사치" not in detail

    def test_token_present_emits_approximation_guidance_text(self) -> None:
        assert "나눠 가른 근사치" in self._detail()

    def test_no_token_makes_long_span_explanation_neutral(self) -> None:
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


class TestDoesNotAssert(Test_record_that_leaves_no_output_token):
    """Think time is output tokens over an assumed rate, so wording stronger than an estimate misleads."""

    def _cause(self, **fields: float) -> str:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        base = {"start_ts": 0.0, "end_ts": 100.0, "tool_sec": 0.0, "think_sec": 0.0, "wait_sec": 0.0}
        base.update(fields)
        breakdown = TimeBreakdown(**base)  # type: ignore[arg-type]
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(800.0, 790.0)
        return formatter.format(self._meta(), diagnosis, breakdown)[1]

    def test_does_not_say_most_if_retry_is_half_or_less(self) -> None:
        detail = self._cause(retry_sec=40.0, wait_sec=60.0)

        assert "시간 대부분이 끊겼다" not in detail
        assert "끊겼다 다시 부르느라 버린 시간이 40.0초" in detail

    def test_does_not_assert_retry_section_is_unrelated_to_request(self) -> None:
        """The verdict is inferred from cache usage, which cannot show the gap is unrelated to effort."""
        detail = self._cause(retry_sec=60.0, wait_sec=40.0)

        assert "effort 와 무관한 구간입니다" not in detail

    def test_a_long_section_description_does_not_assert_the_preceding_tool(self) -> None:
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

    def test_ends_as_cannot_subdivide_when_tokens_unrecorded_and_neither_side_exceeds(self) -> None:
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


class TestWeightDoesNotExceedHundred:
    """If the spans sum above the wall span, shares exceed 100 percent and the table loses credibility."""

    def test_uses_section_sum_as_total_section_when_larger(self) -> None:
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=100.0, tool_sec=60.0, think_sec=0.0, wait_sec=45.0,
        )

        assert breakdown.total_span == 105.0

    def test_larger_total_span_is_used_as_is(self) -> None:
        breakdown = TimeBreakdown(
            start_ts=0.0, end_ts=100.0, tool_sec=10.0, think_sec=0.0, wait_sec=20.0,
        )

        assert breakdown.total_span == 100.0


class TestRecordsWhereRetryCannotBeJudged:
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

    def test_drops_verdict_column_if_no_usage(self) -> None:
        detail = self._detail(reports_cache_usage=False)

        assert "| 판정 |" not in detail
        assert "| 직전 도구 |" in detail

    def test_emits_verdict_column_if_usage_present(self) -> None:
        """Cache usage can exist even without output tokens; the two axes are independent."""
        detail = self._detail(reports_cache_usage=True)

        assert "| 판정 |" in detail

    def test_calculator_passes_usage_capability_through_as_is(self) -> None:
        class usageless_reader(SessionTranscriptReader):
            @property
            def reports_cache_usage(self) -> bool:
                return False

            def read(self, session_id: str) -> list[TranscriptEvent]:
                return [
                    TranscriptEvent(ts=0.0, role="user", kind="text", brief="", output_tokens=None),
                    TranscriptEvent(ts=10.0, role="assistant", kind="text", brief="", output_tokens=None),
                ]

        breakdown = TimeBreakdownCalculator(assumed_tokens_per_sec=40).compute(usageless_reader(), "S1")

        assert breakdown is not None
        assert breakdown.reports_cache_usage is False


class TestCalculatorPassesReaderCapabilityThrough:
    def test_a_reader_that_cannot_tell_gets_the_display_mark_along(self) -> None:
        class indiscriminate_reader(SessionTranscriptReader):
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

        breakdown = TimeBreakdownCalculator(assumed_tokens_per_sec=40).compute(indiscriminate_reader(), "S1")

        assert breakdown is not None
        assert breakdown.splits_tool_time is False
        assert breakdown.reports_output_tokens is False
        assert breakdown.reports_cache_usage is True


class TestRawEngineTextNotIncludedInReport:
    """The report leaves the asking channel, so the type itself must have no field able to carry engine stdout."""

    #: An allowlist: a newly added field name would pass a denylist unnoticed.
    allowed_field: ClassVar[frozenset[str]] = frozenset({
        "elapsed_wall", "mono_elapsed", "started", "model", "model_actual", "effort",
        "num_turns", "reason", "session_id", "resume", "channel", "channel_name",
        "text", "usage", "engine",
    })

    def test_there_is_no_field_in_the_report_type_that_is_not_permitted(self) -> None:
        assert {f.name for f in fields(SlowRequestMeta)} == self.allowed_field

class TestUsageRowBuilder:
    """Token usage is sensitive, so rows are emitted only when the report channel is owner-only."""

    def test_usage_row_appears_in_owner_only_channel(self) -> None:
        builder = UsageRowBuilder(owner_only_channels=frozenset({"TS"}))
        usage = Usage(input_tokens=100, output_tokens=50, cache_creation_tokens=10, cache_read_tokens=20)
        rows = builder.build(usage, troubleshoot_channel="TS")
        assert len(rows) == 1
        assert rows[0][0] == "토큰"
        assert "180" in rows[0][1]

    def test_undeterminable_item_is_not_written_as_0(self) -> None:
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

    def test_undeterminable_present_does_not_write_total_as_final(self) -> None:
        builder = UsageRowBuilder(owner_only_channels=frozenset({"TS"}))
        usage = Usage(
            input_tokens=100, output_tokens=50, unavailable=frozenset({"cache_read_tokens"}),
        )
        detail = builder.build(usage, troubleshoot_channel="TS")[0][1]
        assert detail.startswith("150개 이상")

    def test_when_all_values_are_measured_the_total_is_written_as_is(self) -> None:
        builder = UsageRowBuilder(owner_only_channels=frozenset({"TS"}))
        usage = Usage(input_tokens=100, output_tokens=50, cache_creation_tokens=10, cache_read_tokens=20)
        detail = builder.build(usage, troubleshoot_channel="TS")[0][1]
        assert detail.startswith("180개 (")

    def test_nothing_output_unless_owner_only_channel(self) -> None:
        builder = UsageRowBuilder(owner_only_channels=frozenset({"TS"}))
        usage = Usage(input_tokens=100, output_tokens=50, cache_creation_tokens=10, cache_read_tokens=20)
        rows = builder.build(usage, troubleshoot_channel="다른채널")
        assert rows == []

    def test_gives_reason_when_owner_only_channel_has_no_usage_record(self) -> None:
        builder = UsageRowBuilder(owner_only_channels=frozenset({"TS"}))
        rows = builder.build(None, troubleshoot_channel="TS")
        assert len(rows) == 1
        assert "기록 없음" in rows[0][1]


class TestSlowReportFormatterUsageRow:
    def test_usage_row_present_is_in_summary(self) -> None:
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

    def test_usage_row_absent_is_not_in_summary(self) -> None:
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

    def test_the_sum_of_the_last_assistant_turn_usage_is_the_usage(self) -> None:
        reader = FakeTranscriptReader([
            self._event(1.0, "assistant", input=1, output=2, creation=3, read=4),
            self._event(2.0, "assistant", input=10, output=20, creation=30, read=40),
        ])
        calculator = SessionContextCalculator(context_limit={})
        assert calculator.compute(reader, "s1").used == 100

    def test_non_assistant_turn_not_counted(self) -> None:
        reader = FakeTranscriptReader([
            self._event(1.0, "assistant", input=1, output=2, creation=3, read=4),
            self._event(2.0, "user", input=999),
        ])
        calculator = SessionContextCalculator(context_limit={})
        assert calculator.compute(reader, "s1").used == 10

    def test_assistant_turn_without_usage_is_skipped(self) -> None:
        reader = FakeTranscriptReader([
            self._event(1.0, "assistant", input=1, output=2, creation=3, read=4),
            self._event(2.0, "assistant"),
        ])
        calculator = SessionContextCalculator(context_limit={})
        assert calculator.compute(reader, "s1").used == 10

    def test_usage_is_none_without_record(self) -> None:
        reader = FakeTranscriptReader([])
        calculator = SessionContextCalculator(context_limit={})
        assert calculator.compute(reader, "s1").used is None

    def test_returns_the_limit_too_for_a_model_in_the_table(self) -> None:
        reader = FakeTranscriptReader([])
        calculator = SessionContextCalculator(context_limit={"m": 200000})
        assert calculator.compute(reader, "s1", model="m").limit == 200000

    def test_limit_is_none_for_a_model_not_in_the_table(self) -> None:
        reader = FakeTranscriptReader([])
        calculator = SessionContextCalculator(context_limit={"m": 200000})
        assert calculator.compute(reader, "s1", model="다른모델").limit is None


class TestUsageRowBuilderSessionRow:
    """The session row follows the same channel gate and is dropped entirely when no calculator is given."""

    def _builder(self, used: int | None, limit: int | None) -> UsageRowBuilder:
        class pinned_calculator:
            def compute(
                self, reader: SessionTranscriptReader, session_id: str, model: str | None = None,
            ) -> SessionContext:
                return SessionContext(used=used, limit=limit)

        return UsageRowBuilder(owner_only_channels=frozenset({"TS"}), session_context=pinned_calculator())

    def test_writes_the_ratio_when_the_limit_is_known(self) -> None:
        rows = self._builder(100_000, 200_000).build(
            None, "TS", reader=FakeTranscriptReader([]), session_id="s1", model="m")
        assert rows[1][0] == "세션"
        assert "100k/200k" in rows[1][1]
        assert "50퍼센트" in rows[1][1]

    def test_does_not_write_the_ratio_when_the_limit_is_unknown(self) -> None:
        rows = self._builder(100_000, None).build(
            None, "TS", reader=FakeTranscriptReader([]), session_id="s1", model="m")
        assert "퍼센트" not in rows[1][1]
        assert "한도 미상" in rows[1][1]

    def test_writes_reason_if_usage_unreadable(self) -> None:
        rows = self._builder(None, 200_000).build(
            None, "TS", reader=FakeTranscriptReader([]), session_id="s1", model="m")
        assert "조회 실패" in rows[1][1]

    def test_no_session_row_unless_owner_only_channel(self) -> None:
        rows = self._builder(100_000, 200_000).build(None, "다른채널", session_id="s1", model="m")
        assert rows == []

    def test_no_calculator_means_no_session_row(self) -> None:
        builder = UsageRowBuilder(owner_only_channels=frozenset({"TS"}))
        rows = builder.build(None, "TS", reader=FakeTranscriptReader([]), session_id="s1", model="m")
        assert [row[0] for row in rows] == ["토큰"]


class TestSlowReportFormatterOccurrenceTime:
    """Without an occurrence row, comparing reports means guessing the request time from the Slack post time."""

    def _meta(self, started: float | None) -> SlowRequestMeta:
        return SlowRequestMeta(
            elapsed_wall=900.0, mono_elapsed=900.0, started=started, model="m", model_actual=None,
            effort="high", num_turns=1, reason=None, session_id="s1" * 8, resume=False,
            channel="C1", channel_name="대화방", text="요청",
        )

    def test_writes_request_start_clock_time_in_kst(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(900.0, 900.0)
        summary, _ = formatter.format(self._meta(1788480000.0), diagnosis, None)
        assert "| 발생 | 09:00:00 KST |" in summary

    def test_writes_report_clock_time_when_start_clock_time_missing(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40, now=lambda: 1788480000.0)
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(900.0, 900.0)
        summary, _ = formatter.format(self._meta(None), diagnosis, None)
        assert "| 발생 | 09:00:00 KST |" in summary

    def test_the_occurrence_row_is_the_first_line_of_the_table(self) -> None:
        formatter = SlowReportFormatter(assumed_tokens_per_sec=40)
        diagnosis = ElapsedDiagnostician(sleep_gap_suspect_sec=30).diagnose(900.0, 900.0)
        summary, _ = formatter.format(self._meta(1788480000.0), diagnosis, None)
        # rows[0] is the table head; the "|---" separator is filtered out.
        rows = [line for line in summary.splitlines() if line.startswith("| ")]
        assert rows[1].startswith("| 발생 |")


class TestTurnSignal:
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

    def test_counts_delegation_to_missing_worker_and_review_block(self, tmp_path) -> None:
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

    def test_improvement_plan_opens_with_the_signal(self) -> None:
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

    def test_only_existing_proposal_without_signal(self) -> None:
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
