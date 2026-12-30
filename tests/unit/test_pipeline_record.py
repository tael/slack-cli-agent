"""What a turn leaves in the audit log, the slow-request report and the response archive."""

from __future__ import annotations

import errno
import json
from dataclasses import fields, replace
from pathlib import Path
from typing import Any

import pytest
from pipeline_builders import (
    FakeAuditLog,
    FakeLateAddendum,
    FakePublisher,
    FakeResponseArchive,
    build_pipeline,
    fail_response,
    make_ctx,
    ok_response,
)

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import (
    EngineResponse,
    Usage,
)
from slack_cli_agent.engine.transcript import SessionTranscriptReader, TranscriptEvent
from slack_cli_agent.prompt.sections import SILENT_MARK


class TestTruncatedResponseRecord:
    """gemini returns an answer cut off by --print-timeout as ok=True.

    The failure is a value (raw["truncated"]), not an exception, so it needs its
    own audit field.
    """

    def test_truncated_response_stays_in_audit_as_truncation(self, tmp_path: Path) -> None:
        truncation = replace(ok_response(), raw={"truncated": True})
        pipeline, deps = build_pipeline(responses=[truncation], tmp_path=tmp_path)
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is True
        assert deps["audit"].records[0]["truncated"] is True

    def test_untruncated_response_is_recorded_as_not_truncation(self, tmp_path: Path) -> None:
        """Without the field, 'before instrumentation' and 'not truncated' look the same."""
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx())

        assert deps["audit"].records[0]["truncated"] is False

    def test_session_id_is_adopted_as_success_even_when_truncated(self, tmp_path: Path) -> None:
        """ok=False would drop the engine session_id and lose the conversation ID."""
        truncation = replace(ok_response(session_id="sess-잘림"), raw={"truncated": True})
        pipeline, deps = build_pipeline(responses=[truncation], tmp_path=tmp_path)
        pipeline.handle(make_ctx())

        assert deps["audit"].records[0]["ok"] is True
        assert deps["audit"].records[0]["session_id"] == "sess-잘림"

    def test_silent_truncated_response_stays_as_truncation(self, tmp_path: Path) -> None:
        truncation = replace(ok_response(body=SILENT_MARK), raw={"truncated": True})
        pipeline, deps = build_pipeline(responses=[truncation], tmp_path=tmp_path)
        outcome = pipeline.handle(make_ctx())

        assert outcome.silent is True
        assert deps["audit"].records[0]["truncated"] is True

    def test_truncation_of_failed_response_is_also_kept(self, tmp_path: Path) -> None:
        """gemini reports empty_response when the body is empty after truncation."""
        truncation = replace(fail_response("empty_response"), raw={"truncated": True})
        pipeline, deps = build_pipeline(responses=[truncation] * 2, tmp_path=tmp_path)
        pipeline.handle(make_ctx())

        assert deps["audit"].records[0]["ok"] is False
        assert deps["audit"].records[0]["truncated"] is True


class FakeSlowReporter:

    def __init__(self) -> None:
        self.metas: list[Any] = []

    def maybe_report(self, meta: Any) -> str | None:
        self.metas.append(meta)
        return "1700000002.000000"


class TestSlowRequestReport:
    """Does a request slower than the threshold reach the reporting path?

    The threshold decision belongs to `SlowRequestReporter`; what is verified here
    is that the pipeline calls it and with which values. If it is never called,
    that decision code runs for no request at all.
    """

    def test_successful_request_also_goes_to_report_path(self) -> None:
        reporter = FakeSlowReporter()
        pipeline, _ = build_pipeline(responses=[ok_response()], slow_reporter=reporter)
        pipeline.handle(make_ctx())
        assert len(reporter.metas) == 1

    def test_failed_request_also_goes_to_report_path(self) -> None:
        """Failures are slower still; a timeout is the longest turn.

        A timeout retries with a new session, so two engine responses are needed.
        """
        reporter = FakeSlowReporter()
        pipeline, _ = build_pipeline(
            responses=[fail_response("timeout"), fail_response("timeout")], slow_reporter=reporter
        )
        pipeline.handle(make_ctx())
        assert len(reporter.metas) == 1
        assert reporter.metas[0].reason == "timeout"

    def test_one_request_means_one_report_call(self) -> None:
        """A call on both the success and the failure path would report one request twice."""
        reporter = FakeSlowReporter()
        pipeline, _ = build_pipeline(
            responses=[ok_response(), ok_response(session_id="sess-2")], slow_reporter=reporter
        )
        pipeline.handle(make_ctx())
        pipeline.handle(make_ctx(ts="1700000002.000100", thread_ts="1700000002.000100"))
        assert len(reporter.metas) == 2

    def test_silent_response_also_goes_to_report_path(self) -> None:
        from slack_cli_agent.prompt.sections import SILENT_MARK

        reporter = FakeSlowReporter()
        pipeline, _ = build_pipeline(responses=[ok_response(body=SILENT_MARK)], slow_reporter=reporter)
        pipeline.handle(make_ctx())
        assert len(reporter.metas) == 1

    def test_session_id_returned_by_engine_is_used_in_report(self) -> None:
        """codex names its rollout file with the thread ID the CLI chose. Reporting the
        provisional ID of a thread's first request finds no record under that name.
        """
        reporter = FakeSlowReporter()
        pipeline, _ = build_pipeline(
            responses=[ok_response(session_id="engine-thread-1")], slow_reporter=reporter
        )
        pipeline.handle(make_ctx())
        assert reporter.metas[0].session_id == "engine-thread-1"

    def test_engine_giving_no_session_id_reports_provisional_id(self) -> None:
        reporter = FakeSlowReporter()
        response = EngineResponse(
            ok=True, body="답변입니다", session_id=None, model_actual=None,
            elapsed=1.0, turns=1, usage=None,
        )
        pipeline, _ = build_pipeline(responses=[response], slow_reporter=reporter)
        pipeline.handle(make_ctx())
        assert reporter.metas[0].session_id != ""

    def test_passes_engine_name_that_made_response_to_report(self) -> None:
        """On fallback the answer comes from the secondary engine. Reporting the primary
        name sends the report looking for another format in another path.
        """
        reporter = FakeSlowReporter()
        response = replace(ok_response(), engine="codex")
        pipeline, _ = build_pipeline(responses=[response], slow_reporter=reporter)
        pipeline.handle(make_ctx())
        assert reporter.metas[0].engine == "codex"

    def test_passes_request_start_clock_time(self) -> None:
        """A session record accumulates events from several requests. Without the start
        time the whole session elapsed is analysed instead of this request.
        """
        reporter = FakeSlowReporter()
        pipeline, _ = build_pipeline(responses=[ok_response()], slow_reporter=reporter)
        pipeline.handle(make_ctx())
        assert reporter.metas[0].started is not None

    def test_it_passes_both_the_wall_clock_and_the_monotonic_clock(self) -> None:
        """Both are needed to tell real slowness from the machine having slept."""
        reporter = FakeSlowReporter()
        pipeline, _ = build_pipeline(responses=[ok_response()], slow_reporter=reporter)
        pipeline.handle(make_ctx())
        meta = reporter.metas[0]
        assert meta.elapsed_wall is not None
        assert meta.mono_elapsed is not None

    def test_without_a_reporter_the_processing_just_ends(self) -> None:
        pipeline, _ = build_pipeline(responses=[ok_response()])
        assert pipeline.handle(make_ctx()).ok

    def test_a_report_exception_does_not_overwrite_the_request_processing_result(self) -> None:
        """The report is extra bookkeeping for a request that already finished; its
        failure must not flip a successful response to failed.
        """

        class raising_reporter:
            def maybe_report(self, meta: Any) -> str | None:
                raise RuntimeError("보고 실패")

        pipeline, _ = build_pipeline(responses=[ok_response()], slow_reporter=raising_reporter())
        assert pipeline.handle(make_ctx()).ok


class TestSlowRequestReportAttachmentValues:
    """Do the values attached to the report actually come from the pipeline?

    A reporter that knows the fields still reports empty ones if the pipeline does
    not fill them, losing why the engine exited and what the request spent.
    """

    def test_passes_usage_along(self) -> None:
        reporter = FakeSlowReporter()
        usage = Usage(input_tokens=100, output_tokens=200)
        response = replace(ok_response(), usage=usage)
        pipeline, _ = build_pipeline(responses=[response], slow_reporter=reporter)
        pipeline.handle(make_ctx())
        assert reporter.metas[0].usage is usage

    def test_engine_original_text_is_in_no_field_of_report_object(self) -> None:
        """stdout is the engine response body, so it can carry the channel's
        conversation, files the engine read and linked thread content. The slow
        request report is posted to another channel.

        Instead of clearing fields one by one there is no place for raw output on the
        report object at all, so this test walks every field and catches the same leak
        through a field added later.
        """
        marker = "누출표식9931"
        reporter = FakeSlowReporter()
        response = replace(
            fail_response("usage_limit"),
            raw={"stdout": f"읽은 파일 내용 {marker}", "stderr": f"오류 {marker}"},
        )
        pipeline, _ = build_pipeline(responses=[response], slow_reporter=reporter)
        pipeline.handle(make_ctx())
        meta = reporter.metas[0]
        contained_value = {f.name: str(getattr(meta, f.name)) for f in fields(meta)}
        leaking_field = [name for name, value in contained_value.items() if marker in value]
        assert leaking_field == [], contained_value

    def test_original_does_not_appear_even_in_actual_post_body(self) -> None:
        """The test above observes an intermediate object. A formatter or reporter that
        later receives the raw output by another path is not caught there, so the
        final posted string is checked separately.
        """
        from slack_cli_agent.observability.slow_report import (
            ElapsedDiagnostician,
            SlowReportFormatter,
            SlowRequestReporter,
            TimeBreakdownCalculator,
        )

        marker = "누출표식9931"

        class recording_poster:
            def __init__(self) -> None:
                self.posts: list[str] = []

            def post(
                self, channel: str, thread_ts: Any, text: str, rich: bool,
                *, flat: bool = False,
            ) -> str | None:
                self.posts.append(text)
                return "ts-1"

        class empty_record(SessionTranscriptReader):
            def read(self, session_id: str) -> list[TranscriptEvent]:
                return []

        poster = recording_poster()
        # Reports only go to an owner-only channel; without this nothing is posted
        # and this test observes nothing.
        settings = RuntimeSettings(slow_report_sec=0.0, owner_only_channels=frozenset({"TS"}))
        reporter = SlowRequestReporter(
            publisher=poster,
            calculator=TimeBreakdownCalculator(settings.assumed_tokens_per_sec),
            diagnostician=ElapsedDiagnostician(settings.sleep_gap_suspect_sec),
            formatter=SlowReportFormatter(settings.assumed_tokens_per_sec),
            settings=settings,
            troubleshoot_channel="TS",
            readers=lambda engine: empty_record(),
        )
        response = replace(
            fail_response("usage_limit"),
            raw={"stdout": f"읽은 파일 내용 {marker}", "stderr": f"오류 {marker}"},
        )
        pipeline, _ = build_pipeline(responses=[response], slow_reporter=reporter)
        pipeline.handle(make_ctx())

        assert poster.posts, "보고가 아예 안 나가면 이 시험은 아무것도 안 본다"
        assert not any(marker in body for body in poster.posts), poster.posts


def test_posted_response_is_recorded_under_channel_name():
    """A training batch reads this archive; with nothing recorded it has no material."""
    archive = FakeResponseArchive()
    pipeline, _ = build_pipeline(
        responses=[ok_response("최종 답변")],
        channels={"C1": ChannelConfig(channel_id="C1", name="잡담")},
        response_archive=archive,
    )

    outcome = pipeline.handle(make_ctx(text="질문입니다"))

    assert outcome.ok
    assert len(archive.calls) == 1
    call = archive.calls[0]
    assert call["channel_slug"] == "잡담"
    assert call["user"] == "U1"
    assert call["thread_ts"] == "1700000001.000100"
    assert call["question"] == "질문입니다"
    assert call["body"] == "최종 답변"
    assert call["ok"] is True
    assert call["turns"] == 1


def test_recorded_elapsed_time_is_pipeline_measurement_not_engine_reported_value():
    """codex always reports elapsed=0.0 instead of filling the value in. The audit
    record uses the pipeline's own wall-clock time, so the archive has to use the
    same value for the two records to be comparable.
    """
    archive = FakeResponseArchive()
    clock = iter([1000.0, 1007.52])
    pipeline, _ = build_pipeline(
        responses=[ok_response()],
        response_archive=archive,
        now=lambda: next(clock),
    )

    pipeline.handle(make_ctx())

    assert archive.calls[0]["elapsed_sec"] == pytest.approx(7.52)


def test_no_channel_config_records_by_channel_id():
    archive = FakeResponseArchive()
    pipeline, _ = build_pipeline(responses=[ok_response()], response_archive=archive)

    pipeline.handle(make_ctx())

    assert archive.calls[0]["channel_slug"] == "C1"


def test_dm_recorded_under_one_slug():
    """A separate knowledge file and archive per DM would split them apart."""
    archive = FakeResponseArchive()
    pipeline, _ = build_pipeline(responses=[ok_response()], response_archive=archive)

    pipeline.handle(make_ctx(channel="D0AAA"))

    assert archive.calls[0]["channel_slug"] == "dm"


def test_knowledge_alias_becomes_the_record_slug():
    """Pairs that share knowledge archive to the same place."""
    archive = FakeResponseArchive()
    pipeline, _ = build_pipeline(
        responses=[ok_response()],
        channels={"C1": ChannelConfig(channel_id="C1", name="개발-비공개", knowledge="개발")},
        response_archive=archive,
    )

    pipeline.handle(make_ctx())

    assert archive.calls[0]["channel_slug"] == "개발"


def test_response_goes_out_as_is_even_if_recording_fails():
    """The archive is extra material for a request that already finished; the answer
    is not thrown away for it.
    """
    archive = FakeResponseArchive(fail=True)
    publisher = FakePublisher()
    pipeline, _ = build_pipeline(
        responses=[ok_response()], publisher=publisher, response_archive=archive
    )

    outcome = pipeline.handle(make_ctx())

    assert outcome.ok
    assert len(publisher.posted) == 1


def test_silent_request_is_not_recorded():
    """There is no posted response. An empty body would be read as material by the
    batch.
    """
    archive = FakeResponseArchive()
    pipeline, _ = build_pipeline(
        responses=[ok_response(SILENT_MARK)], response_archive=archive
    )

    pipeline.handle(make_ctx())

    assert archive.calls == []


def test_engine_failure_is_not_recorded():
    archive = FakeResponseArchive()
    pipeline, _ = build_pipeline(responses=[fail_response()], response_archive=archive)

    pipeline.handle(make_ctx())

    assert archive.calls == []


class TestActuallyRunModelRecordedInRecord:
    """If the engine fills the value but it never reaches the audit record, the
    'actual' column of the troubleshooting table stays empty forever. review/base.py
    reads that record.
    """

    def test_record_contains_model_actual(self, tmp_path: Path) -> None:
        response = replace(ok_response(), model_actual="claude-haiku-4-5")
        pipeline, deps = build_pipeline(responses=[response], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1"))

        record = deps["audit"].records[-1]
        assert record["model_actual"] == "claude-haiku-4-5"

    def test_request_model_column_is_request_value_as_is(self, tmp_path: Path) -> None:
        """The requested-model column stays as requested even when the actual differs.
        Sharing one column loses what was asked for.
        """
        response = replace(ok_response(), model_actual="claude-haiku-4-5")
        pipeline, deps = build_pipeline(responses=[response], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1"))

        record = deps["audit"].records[-1]
        assert record["model"] == "model-general"

    def test_if_unknown_the_key_is_not_put_in(self, tmp_path: Path) -> None:
        """An empty value blurs 'same as requested' and 'unknown'."""
        response = replace(ok_response(), model_actual=None)
        pipeline, deps = build_pipeline(responses=[response], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1"))

        assert "model_actual" not in deps["audit"].records[-1]

    def test_silent_request_is_also_kept(self, tmp_path: Path) -> None:
        """The silent path only records and never posts. Leaving that one place out loses
        that request's model for good.
        """
        response = replace(
            ok_response(body=f"{SILENT_MARK} 답할 것이 없습니다"),
            model_actual="claude-haiku-4-5",
        )
        pipeline, deps = build_pipeline(responses=[response], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1"))

        assert deps["audit"].records[-1]["model_actual"] == "claude-haiku-4-5"

    def test_failed_request_is_also_kept(self, tmp_path: Path) -> None:
        response = replace(fail_response(), model_actual="claude-haiku-4-5")
        pipeline, deps = build_pipeline(responses=[response, response], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1"))

        assert deps["audit"].records[-1]["model_actual"] == "claude-haiku-4-5"


class relocating_channel:
    """Registry whose slug changes while the request is handled: the first lookup
    returns the old name, later ones the new one.
    """

    def __init__(self) -> None:
        self.calls = 0

    def get(self, channel_id: str) -> ChannelConfig:
        self.calls += 1
        name = "옛이름" if self.calls == 1 else "새이름"
        return ChannelConfig(channel_id=channel_id, name=name)


def test_relocation_finished_during_request_records_with_new_slug():
    """Pinning the slug at request start writes to the old path after the move
    finished, resurrecting the directory just moved away.
    """
    archive = FakeResponseArchive()
    pipeline, _ = build_pipeline(
        responses=[ok_response("최종 답변")],
        channels=relocating_channel(),
        response_archive=archive,
    )

    pipeline.handle(make_ctx())

    assert archive.calls[0]["channel_slug"] == "새이름"


class TestPerModelUsageLeftInRequestRecord:
    """Per-model usage and the cost the engine reported have to be in the request
    record to aggregate advisor models separately.
    """

    @staticmethod
    def _table(out: int, cost: float) -> dict[str, Any]:
        from slack_cli_agent.engine.base import ModelUsage
        return {
            "claude-sonnet-5-5": ModelUsage(output_tokens=out, cost_usd=cost),
            "claude-opus-5-5": ModelUsage(output_tokens=out * 2, cost_usd=cost * 3),
        }

    def test_the_advisor_model_remains_separately(self, tmp_path: Path) -> None:
        response = replace(ok_response(), model_usage=self._table(100, 0.1))
        pipeline, deps = build_pipeline(responses=[response], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1"))

        record = deps["audit"].records[-1]["model_usage"]
        assert record["claude-opus-5-5"]["output_tokens"] == 200
        assert record["claude-opus-5-5"]["cost_usd"] == pytest.approx(0.3)
        assert record["claude-sonnet-5-5"]["cost_usd"] == pytest.approx(0.1)
        json.dumps(deps["audit"].records[-1], ensure_ascii=False)

    def test_uses_cumulative_table_of_last_call_when_rerun_exists(self, tmp_path: Path) -> None:
        """A rerun continues the same session and the table is cumulative. Keeping the
        first call's table drops the rerun's tokens from the record.
        """
        first_item = replace(ok_response("본문 " * 40), model_usage=self._table(100, 0.1))
        reworked = replace(ok_response("고친 본문 " * 40), model_usage=self._table(150, 0.2))
        pipeline, deps = build_pipeline(
            responses=[first_item, reworked], late_addendum=FakeLateAddendum("새 말", "1700000009.000000"),
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="U1"))

        record = deps["audit"].records[-1]["model_usage"]
        assert record["claude-sonnet-5-5"]["output_tokens"] == 150

    def test_failure_and_silence_are_also_kept(self, tmp_path: Path) -> None:
        for response in (
            replace(fail_response(), model_usage=self._table(5, 0.01)),
            replace(ok_response(body=f"{SILENT_MARK} 없음"), model_usage=self._table(5, 0.01)),
        ):
            pipeline, deps = build_pipeline(responses=[response, response], tmp_path=tmp_path)
            pipeline.handle(make_ctx(user="U1"))
            assert "claude-opus-5-5" in deps["audit"].records[-1]["model_usage"]

    def test_no_key_is_put_in_when_there_is_no_table(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1"))
        assert "model_usage" not in deps["audit"].records[-1]

    def test_also_records_the_session_that_issued_the_table(self, tmp_path: Path) -> None:
        """Aggregation subtracts the previous row within a session. After a failed run or
        a session reset, the row's session_id and the table's session can differ.
        """
        response = replace(ok_response(session_id="eng-s"), model_usage=self._table(1, 0.01))
        pipeline, deps = build_pipeline(responses=[response], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1"))
        assert deps["audit"].records[-1]["model_usage_session"] == "eng-s"


class TestRouterShadowRecord:
    """The rule router result is kept on the request row. It is record-only, so the
    handling result is unchanged.
    """

    def test_the_hit_result_remains_on_the_request_row(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx(text="오늘 서울 날씨 알려줘"))

        rec = deps["audit"].records[0]
        assert rec["route_workflow_id"] == "web-lookup"
        assert rec["route_matched"] is True
        assert rec["route_reason"].startswith("rule:web-lookup:")
        assert rec["router_version"] == "rule-v6"
        assert "route_error" not in rec

    def test_a_miss_is_also_left_on_the_row(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx(text="이 함수가 왜 느린지 설명해 줘"))

        rec = deps["audit"].records[0]
        assert rec["route_workflow_id"] == "deep"
        assert rec["route_matched"] is False
        assert rec["route_reason"] == "no-rule"

    def test_resumption_turn_passes_to_router_input(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response(), ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx(text="첫 질문입니다 길게 써서 후속이 아니게 한다 1234567890"))
        pipeline.handle(make_ctx(text="다시.", ts="1700000002.000100"))

        first, second = deps["audit"].records
        assert first["resumed"] is False
        assert first["route_workflow_id"] == "deep"
        assert second["resumed"] is True
        assert second["route_workflow_id"] == "followup"

    def test_resumption_turn_removes_own_answer_from_transcript(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response(), ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx(text="첫 질문입니다 길게 써서 후속이 아니게 한다 1234567890"))
        pipeline.handle(make_ctx(text="다음 질문", ts="1700000002.000100"))

        first, second = deps["transcript"].calls
        assert first["exclude_self"] is False
        assert second["after_ts"] is not None
        assert second["exclude_self"] is True

    def test_stays_in_failed_request_row_too(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[fail_response("usage_limit")], tmp_path=tmp_path)
        pipeline.handle(make_ctx(text="오늘 서울 날씨 알려줘"))

        rec = deps["audit"].records[0]
        assert rec["ok"] is False
        assert rec["route_workflow_id"] == "web-lookup"

    def test_a_router_exception_leaves_the_request_normal_and_records_route_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def boom(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("라우터 고장")

        monkeypatch.setattr("slack_cli_agent.core.pipeline_record.route", boom)
        pipeline, deps = build_pipeline(responses=[ok_response(body="정상 답")], tmp_path=tmp_path)
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is True
        assert deps["publisher"].posted[0]["text"] == "정상 답"
        rec = deps["audit"].records[0]
        assert rec["ok"] is True
        assert rec["route_error"] == "RuntimeError: 라우터 고장"
        assert "route_workflow_id" not in rec


class _FullDiskAuditLog(FakeAuditLog):
    def record_request(self, **fields: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")


def test_a_posted_answer_stands_when_the_request_row_cannot_be_written():
    publisher = FakePublisher()
    pipeline, _ = build_pipeline(
        responses=[ok_response("최종 답변")], publisher=publisher, audit=_FullDiskAuditLog(),
    )

    outcome = pipeline.handle(make_ctx())

    assert outcome.ok
    assert len(publisher.posted) == 1
