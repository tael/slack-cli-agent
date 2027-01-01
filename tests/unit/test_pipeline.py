"""RequestPipeline: the order of the stages, the engine call and its failures.

All dependencies are stubs; their real behaviour is verified in their own test
modules, so these tests cover only the pipeline's assembly, ordering and error
handling.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pipeline_builders import (
    FakePublisher,
    _tool_policy,
    build_pipeline,
    fail_response,
    make_ctx,
    ok_response,
)
from pipeline_fakes import FakeReactions
from pipeline_support import swap

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import (
    EngineRequest,
    EngineResponse,
    FailureDetail,
    Usage,
)
from slack_cli_agent.observability.progress import ProgressCoordinator
from slack_cli_agent.observability.progress_hook import append_tool
from slack_cli_agent.prompt.sections import SILENT_MARK
from slack_cli_agent.session.ports import SessionKey
from slack_cli_agent.slack.progress import NoProgressSink


class _Explodes:
    """Stub that raises from a dependency other than the engine."""

    def compose(self, ctx: Any) -> str:
        raise RuntimeError("프롬프트 조립 중 고장")

    def compose_with_report(self, ctx: Any) -> tuple[str, Any]:
        """Same entry point as the real composer; this is the one the pipeline calls."""
        from slack_cli_agent.prompt.composer import PromptBudgetReport

        text = self.compose(ctx)
        return text, PromptBudgetReport(
            budget_bytes=None,
            bytes_before=len(text.encode("utf-8")),
            bytes_after=len(text.encode("utf-8")),
            omitted_document_count=0,
            omitted_document_bytes=0,
        )


class TestEngineSuccess:
    def test_success_leads_to_ok_and_sending(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response(body="반갑습니다")], tmp_path=tmp_path)
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is True
        assert outcome.silent is False
        assert outcome.posted_ts == deps["publisher"]._posted_ts
        assert deps["publisher"].posted[0]["text"] == "반갑습니다"

    def test_audit_record_remains_on_success_too(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx())

        assert len(deps["audit"].records) == 1
        assert deps["audit"].records[0]["ok"] is True

    def test_audit_keeps_original_text_and_post_ts_of_posted_reply(self, tmp_path: Path) -> None:
        """Format review corrects against the raw posted text, not the rich-channel
        notification preview, so the audit record has to keep it.
        """
        pipeline, deps = build_pipeline(responses=[ok_response(body="| 표 |\n|---|")], tmp_path=tmp_path)
        pipeline.handle(make_ctx(text="질문입니다"))

        rec = deps["audit"].records[0]
        assert rec["answer"] == deps["publisher"].posted[0]["text"]
        assert rec["answer_ts"] == deps["publisher"]._message_ts[0]
        assert rec["question"] == "질문입니다"

    def test_records_actually_posted_body_excluding_csv_block(self, tmp_path: Path) -> None:
        """Posting lifts csv blocks out into files. An audit record that kept the blocks
        would let format review --update put the csv back into the message.
        """
        body = "결과입니다\n\n```csv\na,b\n1,2\n```"
        pipeline, deps = build_pipeline(responses=[ok_response(body=body)], tmp_path=tmp_path)
        pipeline.handle(make_ctx())

        rec = deps["audit"].records[0]
        assert "a,b" not in rec["answer"]
        assert "csv_1.csv" in rec["answer"]

    def test_reply_ts_is_the_first_fragment_ts_not_the_thread_parent(self, tmp_path: Path) -> None:
        """Recording the thread parent ts would make a format review aimed at the parent
        pick a later reply and overwrite the parent with that body.
        """
        pub = FakePublisher(posted_ts="1000.000000", message_ts=("1300.000100", "1300.000200"))
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path, publisher=pub)
        outcome = pipeline.handle(make_ctx())

        rec = deps["audit"].records[0]
        assert outcome.posted_ts == "1000.000000"
        assert rec["answer_ts"] == "1300.000100"
        assert rec["answer_parts"] == ["1300.000100", "1300.000200"]

    def test_attaches_no_marker_itself_and_leaves_both_marks_to_the_caller(self, tmp_path: Path) -> None:
        """Ingress or the worker already put the in-progress mark on, and the worker sets the
        final one. A third in-progress call here costs a Slack round trip on every turn.
        """
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        outcome = pipeline.handle(make_ctx())

        assert deps["reactions"].events == []
        assert outcome.ok is True
        assert outcome.watching is False
        assert outcome.silent is False

    def test_audit_record_carries_user_and_turn_count(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1"))

        record = deps["audit"].records[0]
        assert record["user"] == "U1"
        assert record["turns"] == 1


class TestEngineFailure:
    def test_failure_returns_ok_false_and_reason(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[fail_response("usage_limit"), fail_response("usage_limit")],
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is False
        assert outcome.failure
        assert outcome.posted_ts == ""
        assert not deps["publisher"].posted

    def test_failure_is_also_left_in_audit(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[fail_response("usage_limit")], tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert len(deps["audit"].records) == 1
        assert deps["audit"].records[0]["ok"] is False

    def test_failure_diagnostic_value_stays_in_audit(self, tmp_path: Path) -> None:
        """The reason alone does not say what went wrong."""
        pipeline, deps = build_pipeline(
            responses=[fail_response("nonzero_exit", FailureDetail(exit_code=137))] * 2,
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert deps["audit"].records[0]["failure_detail"] == "exit_code=137"

    def test_without_diagnostic_values_there_is_no_audit_item_either(self, tmp_path: Path) -> None:
        """An empty value adds one meaningless field to every record."""
        pipeline, deps = build_pipeline(
            responses=[fail_response("nonzero_exit")] * 2, tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert "failure_detail" not in deps["audit"].records[0]

    def test_user_remains_and_turn_count_stays_unknown_on_failure(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[fail_response("usage_limit")], tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="U1"))

        record = deps["audit"].records[0]
        assert record["user"] == "U1"
        assert record["turns"] is None

    def test_reports_failure_as_result_not_marker(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[fail_response("usage_limit")], tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert "failed" not in [name for name, _channel, _ts in deps["reactions"].events]
        assert outcome.ok is False
        assert outcome.failure

    def test_engine_reported_usage_stays_in_audit_even_on_failure(self, tmp_path: Path) -> None:
        """A failed turn still spends tokens; dropping it under-counts usage and delays
        the exhaustion estimate. gemini and codex report usage on failures too.
        """
        failure = replace(
            fail_response("nonzero_exit"),
            usage=Usage(input_tokens=11, output_tokens=22),
        )
        pipeline, deps = build_pipeline(responses=[failure] * 2, tmp_path=tmp_path)
        pipeline.handle(make_ctx())

        record = deps["audit"].records[0]
        assert record["ok"] is False
        assert record["usage"] == {
            "input_tokens": 11, "output_tokens": 22,
            "cache_creation_tokens": 0, "cache_read_tokens": 0,
            "unavailable": [],
        }

    def test_engine_giving_no_usage_leaves_absence_in_audit_too(self, tmp_path: Path) -> None:
        """Filling in 0 makes an unknown value and a real 0 look the same."""
        pipeline, deps = build_pipeline(
            responses=[fail_response("nonzero_exit")] * 2, tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert deps["audit"].records[0]["usage"] is None


class TestExceptionProcessing:
    def test_exception_at_any_step_does_not_leak_outside(self, tmp_path: Path) -> None:
        pipeline, _deps = build_pipeline(
            responses=[ok_response()], composer=_Explodes(), tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is False
        assert "고장" in outcome.failure

    def test_audit_record_remains_even_on_exception(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response()], composer=_Explodes(), tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert len(deps["audit"].records) == 1
        assert deps["audit"].records[0]["ok"] is False

    def test_on_exception_user_remains_and_turn_count_is_unknown(self, tmp_path: Path) -> None:
        """No EngineResponse exists after an exception, so the turn count is unknown
        rather than 0.
        """
        pipeline, deps = build_pipeline(
            responses=[ok_response()], composer=_Explodes(), tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="U1"))

        record = deps["audit"].records[0]
        assert record["user"] == "U1"
        assert record.get("turns") is None

    def test_even_on_exception_failure_is_reported_as_result(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response()], composer=_Explodes(), tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert "failed" not in [name for name, _channel, _ts in deps["reactions"].events]
        assert outcome.ok is False


class TestSessionResumeFailure:
    def test_when_taking_over_fails_calls_once_more_with_new_session(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[fail_response("nonzero_exit"), ok_response(body="새 세션 답")],
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is True
        assert len(deps["runner"].calls) == 2
        assert deps["runner"].calls[1].resume is False
        assert deps["runner"].calls[1].session_id != deps["runner"].calls[0].session_id

    def test_new_session_retry_is_left_in_audit_record(self, tmp_path: Path) -> None:
        """Without an audit field the retry leaves no trace that context was reset."""
        pipeline, deps = build_pipeline(
            responses=[fail_response("nonzero_exit"), ok_response(body="새 세션 답")],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert deps["audit"].records[0]["context_reset"] is True

    def test_stays_false_when_no_retry(self, tmp_path: Path) -> None:
        """Always write the key; otherwise 'no reset' and 'before instrumentation' look
        the same.
        """
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx())

        assert deps["audit"].records[0]["context_reset"] is False

    @pytest.mark.parametrize("written", [False, True])
    def test_next_turn_resumes_a_failed_session_only_if_the_engine_wrote_it(
        self, tmp_path: Path, written: bool,
    ) -> None:
        pipeline, parts = build_pipeline(responses=[fail_response(), fail_response(), ok_response()])
        record = tmp_path / "session.jsonl"
        if written:
            record.write_text("{}\n", encoding="utf-8")
        swap(pipeline, transcript_file=lambda _engine, _session, _workdir: record)
        pipeline.handle(make_ctx(ts="1.1", thread_ts="1.1"))
        pipeline.handle(make_ctx(ts="1.2", thread_ts="1.1"))
        _first, retried, following = parts["runner"].calls
        assert following.resume is written
        assert (following.session_id == retried.session_id) is written

    def test_limit_exhaustion_does_not_retry_with_a_new_session(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[fail_response("usage_limit")], tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is False
        assert len(deps["runner"].calls) == 1


class TestAttachmentFile:
    """If the pipeline does not fill files/missed_files, the attachment part appears
    in no request.
    """

    def test_puts_the_attachment_in_prompt_context(self) -> None:
        files = ({"name": "a.png", "mimetype": "image/png", "local_path": "/tmp/a.png"},)
        pipeline, parts = build_pipeline(responses=[ok_response()])
        pipeline.handle(make_ctx(files=files, missed_files=1))
        assert parts["composer"].contexts[0].files == files
        assert parts["composer"].contexts[0].missed_files == 1

    def test_no_attachment_gives_empty_context(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response()])
        pipeline.handle(make_ctx())
        assert parts["composer"].contexts[0].files == ()
        assert parts["composer"].contexts[0].missed_files == 0


class TestVoiceAttachmentTranscribedInWorker:
    """Transcribing in the socket handler holds back the receipt reaction and later
    events for the whole clip, so transcription happens after the queue.
    """

    def test_loads_transcribed_speech_without_adding_a_marker_of_its_own(self) -> None:
        reactions = FakeReactions()
        order: list[list[tuple[str, str, str]]] = []

        def fake(path: str) -> tuple[str | None, str]:
            order.append(list(reactions.events))
            return "회의 잡아 줘", ""

        files = (
            {"name": "voice.m4a", "mimetype": "audio/mp4", "local_path": "/a/voice.m4a"},
            {"name": "a.png", "mimetype": "image/png", "local_path": "/a/a.png"},
        )
        pipeline, parts = build_pipeline(
            responses=[ok_response()], reactions=reactions, transcriber=fake,
        )
        pipeline.handle(make_ctx(files=files))

        voice, photo = parts["composer"].contexts[0].files
        assert voice["transcript"] == "회의 잡아 줘"
        assert "transcript" not in photo
        assert order == [[]]

    def test_without_a_dictation_engine_it_carries_the_failure_reason(self) -> None:
        files = ({"name": "voice.m4a", "mimetype": "audio/mp4", "local_path": "/a/voice.m4a"},)
        pipeline, parts = build_pipeline(responses=[ok_response()])
        pipeline.handle(make_ctx(files=files))
        voice = parts["composer"].contexts[0].files[0]
        assert "받아쓰기 엔진이 설정되지 않았다" in voice["transcript_error"]


class TestAttachmentDirectoryOpenedOnlyToThatFilesLocation:
    """Putting the whole attach_dir in readable_dirs lets one request's engine list
    the root and read other conversations' attachments. Only the parent directory
    of the files this request received belongs there.
    """

    def test_attachment_file_parent_directory_is_carried_in_the_request(self, tmp_path: Path) -> None:
        parent = tmp_path / "attach" / "1700000001.000100"
        files = ({"name": "a.png", "local_path": str(parent / "a.png")},)
        pipeline, parts = build_pipeline(responses=[ok_response()])

        pipeline.handle(make_ctx(files=files))

        assert parent in parts["runner"].calls[0].readable_dirs

    def test_no_attachment_means_no_addition(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response()])

        pipeline.handle(make_ctx())

        assert parts["runner"].calls[0].readable_dirs == ()


class TestEngineIssuedSessionId:
    """Is the session ID the engine returned applied to the mapping?

    If it is not, the next request resumes with an ID the engine does not know.
    """

    def test_reflects_session_id_of_response(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response(session_id="엔진발급")])
        ctx = make_ctx()
        pipeline.handle(ctx)
        decision = parts["sessions"].resolve(
            SessionKey(scope="thread", key=f"{ctx.channel}:{ctx.thread_ts}"), engine="fake-engine"
        )
        assert decision.session_id == "엔진발급"

    def test_session_id_of_failed_response_is_not_applied(self) -> None:
        """Store only after success: an ID issued by a failed run breaks the next request
        as well.

        A failure triggers a new-session retry, so the mapped ID does change; what is
        checked is that it is not the ID the failed response carried.
        """
        broken = replace(fail_response(), session_id="실패응답ID")
        pipeline, parts = build_pipeline(responses=[broken, broken])
        ctx = make_ctx()
        pipeline.handle(ctx)
        after = parts["sessions"].resolve(
            SessionKey(scope="thread", key=f"{ctx.channel}:{ctx.thread_ts}"), engine="fake-engine"
        ).session_id
        assert after != "실패응답ID"


class TestEngineCallPath:
    """Does the pipeline avoid calling the runner directly?

    Calling `EngineRunner.run(engine, request)` directly skips `FallbackEngine.run()`
    even with a fallback configured, so engine switching and state recording on a
    usage limit are skipped entirely. The pipeline must see one invoker only.
    """

    def test_goes_through_call_component_injected_by_request(self, tmp_path: Path) -> None:
        received_request: list[Any] = []

        class call_part:
            def invoke(self, request):
                received_request.append(request)
                return EngineResponse(
                    ok=True, body="답", session_id="s1", model_actual=None,
                    elapsed=0.1, turns=1, usage=None, raw={},
                )

        pipeline, _parts = build_pipeline(
            tmp_path=tmp_path,
            responses=[EngineResponse(
                ok=True, body="쓰이지 않는다", session_id="s0", model_actual=None,
                elapsed=0.1, turns=1, usage=None, raw={},
            )],
        )
        swap(pipeline, invoker=call_part())
        pipeline.handle(make_ctx())
        assert len(received_request) == 1

    def test_rewriting_goes_through_the_same_component_too(self, tmp_path: Path) -> None:
        """If only the rerun calls the runner directly, no switching happens on that path."""
        import inspect

        from slack_cli_agent.core import pipeline, pipeline_reply

        for cls in (pipeline.RequestPipeline, pipeline_reply.ReplyStage):
            assert "self._runner.run(" not in inspect.getsource(cls)


class _HookWritingInvoker:
    """Appends to each call's progress log the way the engine's progress hook does."""

    def __init__(self, responses: list[EngineResponse]) -> None:
        self._responses = responses
        self.logged: list[bool] = []

    def invoke(self, request: EngineRequest) -> EngineResponse:
        self.logged.append(request.progress_log is not None)
        if request.progress_log is not None:
            append_tool(request.progress_log, "Bash")
        return self._responses.pop(0)


class TestProgressLogAfterTheCardCloses:
    def test_a_rerun_after_the_card_closed_leaves_no_progress_log(self, tmp_path: Path) -> None:
        """Only the card's close deletes the log, so a later rerun must not write it again."""
        pipeline, deps = build_pipeline(responses=[], tmp_path=tmp_path)
        progress_dir = tmp_path / "progress"
        invoker = _HookWritingInvoker([ok_response(body=SILENT_MARK), ok_response(body="다시 답합니다")])
        swap(
            pipeline,
            progress=ProgressCoordinator(
                RuntimeSettings(progress_tick_sec=0.01), lambda channel, thread_ts, user: NoProgressSink(),
                progress_dir,
            ),
            invoker=invoker,
        )
        pipeline.handle(make_ctx())

        assert deps["publisher"].posted[0]["text"] == "다시 답합니다"
        # The call while the card is open still logs; only the rerun after it does not.
        assert invoker.logged == [True, False]
        assert list(progress_dir.iterdir()) == []


class TestSetsExecutionGuaranteeRequirement:
    """The enforcing part lives in the runner, but it only fires if something sets
    the requirement.
    """

    def _request(self, tmp_path: Path, tools: tuple[str, ...], **channel_config: Any) -> EngineRequest:
        channels = {"C1": ChannelConfig(channel_id="C1", **channel_config)} if channel_config else {}
        pipeline, parts = build_pipeline(
            responses=[ok_response()], tmp_path=tmp_path,
            tool_policy=_tool_policy(tools), channels=channels,
        )
        pipeline.handle(make_ctx())
        runner: Any = parts["runner"]
        return runner.calls[0]

    def test_an_allowlist_requirement_is_attached_to_a_request_given_tools(self, tmp_path: Path) -> None:
        requirement = self._request(tmp_path, ("Read", "Grep")).requirements
        assert requirement.tool_restriction is not None
        assert requirement.downgradable_axes == frozenset({"tool_restriction"})

    def test_strict_channel_gives_no_relaxation(self, tmp_path: Path) -> None:
        requirement = self._request(tmp_path, ("Read",), tool_enforcement="strict").requirements
        assert requirement.downgradable_axes == frozenset()

    def test_no_tool_means_no_requirement(self, tmp_path: Path) -> None:
        assert self._request(tmp_path, ()).requirements.tool_restriction is None


class TestRequestCorrelationKey:
    """capability records are written per execution attempt. If fallback and retry
    mix in as separate events, there is no per-request aggregation.
    """

    def test_correlation_key_attached_per_request(self, tmp_path: Path) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx())
        runner: Any = parts["runner"]
        assert runner.calls[0].request_id

    def test_different_request_means_different_key(self, tmp_path: Path) -> None:
        pipeline, parts = build_pipeline(
            responses=[ok_response(), ok_response()], tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        pipeline.handle(make_ctx(ts="2.0"))
        runner: Any = parts["runner"]
        assert runner.calls[0].request_id != runner.calls[1].request_id
