"""Posting the answer or the failure notice, and what runs after the post."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pipeline_builders import (
    FakeAuditLog,
    FakePublisher,
    FakeQuestionLiveness,
    FakeResponseArchive,
    FakeToolPostMerge,
    build_pipeline,
    fail_response,
    make_ctx,
    ok_response,
)
from pipeline_support import swap

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.core.errors import MissingPromptError, PartialPostError, SlackError
from slack_cli_agent.engine.base import (
    EngineResponse,
)
from slack_cli_agent.observability.audit import IncidentKind
from slack_cli_agent.slack.publisher import PostReceipt

_SECRET_PATH = "/Users/example/.state/prompts/watch_background_rules.md"


class _ExplodesMissingPrompt:
    """Stub for the outage: a prompt file the loaded code asks for is not on disk."""

    def compose_with_report(self, ctx: Any) -> tuple[str, Any]:
        raise MissingPromptError(f"프롬프트 파일을 읽지 못했다: {_SECRET_PATH}")

    def instruction_fingerprint(self, stable: Any = None) -> str:
        raise MissingPromptError(f"프롬프트 파일을 읽지 못했다: {_SECRET_PATH}")


class TestFailureNoticeShownToPerson:
    """A user who cannot see the reason just calls again, burning another run."""

    def test_user_facing_guidance_is_posted_to_thread(self, tmp_path: Path) -> None:
        guidance = "구독 사용 한도에 걸려 지금은 답할 수 없습니다."
        pipeline, deps = build_pipeline(
            responses=[fail_response("usage_limit", body=guidance, user_facing=True)],
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is False
        assert [p["text"] for p in deps["publisher"].posted] == [guidance]

    def test_engine_original_text_failure_is_not_posted(self, tmp_path: Path) -> None:
        """gemini puts the CLI error string straight into body; posting that sends
        internals to the channel.
        """
        pipeline, deps = build_pipeline(
            responses=[fail_response("is_error", body="Traceback ... /Users/x/키")] * 2,
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert deps["publisher"].posted == []

    def test_failure_remains_even_if_guidance_is_posted(self, tmp_path: Path) -> None:
        """Flipping it to success would misalign the reactions and the queue record."""
        pipeline, deps = build_pipeline(
            responses=[fail_response("usage_limit", body="한도", user_facing=True)],
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is False
        assert deps["audit"].records[0]["ok"] is False


class TestInternalExceptionAlsoShowsReason:
    """A failed request with no reason posted leaves the asker to call again."""

    def test_on_an_internal_exception_the_reason_is_posted_to_the_thread(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response()], composer=_ExplodesMissingPrompt(), tmp_path=tmp_path,
        )
        ctx = make_ctx()
        outcome = pipeline.handle(ctx)

        assert outcome.ok is False
        assert len(deps["publisher"].posted) == 1
        posted = deps["publisher"].posted[0]
        assert posted["thread_ts"] == ctx.thread_ts
        assert "처리하지 못했습니다" in posted["text"]

    def test_guidance_does_not_carry_exception_original_text(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response()], composer=_ExplodesMissingPrompt(), tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert _SECRET_PATH not in deps["publisher"].posted[0]["text"]

    def test_failure_remains_even_if_guidance_is_posted(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response()], composer=_ExplodesMissingPrompt(), tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is False
        assert deps["audit"].records[0]["ok"] is False

    def test_guidance_post_failure_raises_no_exception(self, tmp_path: Path) -> None:
        class BoomPublisher(FakePublisher):
            def post(self, channel, thread_ts, text, rich, *, flat=False):  # type: ignore[no-untyped-def]
                raise RuntimeError("게시 실패")

        pipeline, _deps = build_pipeline(
            responses=[ok_response()], composer=_ExplodesMissingPrompt(),
            publisher=BoomPublisher(), tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is False

    def test_does_not_append_guidance_if_an_exception_occurs_after_posting_the_response(self, tmp_path: Path) -> None:
        """A notice under a correct answer reads as the answer having failed.

        The watch verdict record runs after the answer is up and is not wrapped,
        so an incident-log failure there reaches `handle`.
        """
        class BoomIncidents(FakeAuditLog):
            def record(self, kind: str, **fields: Any) -> None:
                raise RuntimeError("사건 기록 실패")

        pipeline, deps = build_pipeline(
            responses=[ok_response(body="답변입니다")], audit=BoomIncidents(), tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert [p["text"] for p in deps["publisher"].posted] == ["답변입니다"]


class TestJustBeforeSendQuestionSurvivalCheck:
    """Right before posting, check the question is still in that thread.

    If it was deleted the answer is not posted: the coordinates taken at receipt
    now point at someone else's thread, leaving the answer stranded.
    """

    def test_if_the_question_was_erased_the_answer_is_not_posted(self) -> None:
        checker = FakeQuestionLiveness(False)
        pipeline, parts = build_pipeline(
            responses=[ok_response("답")], origin_alive=checker,
        )
        pipeline.handle(make_ctx())
        assert parts["publisher"].posted == []
        assert checker.calls

    def test_when_deleted_it_is_recorded_as_origin_deleted(self) -> None:
        pipeline, parts = build_pipeline(
            responses=[ok_response("답")], origin_alive=FakeQuestionLiveness(False),
        )
        pipeline.handle(make_ctx())
        assert any(
            i["kind"] == IncidentKind.ORIGIN_DELETED for i in parts["audit"].incidents
        )

    def test_a_turn_is_counted_as_success_even_if_not_posted_because_it_was_deleted(self) -> None:
        """The engine ran and spent tokens. Only the posting was withheld."""
        pipeline, parts = build_pipeline(
            responses=[ok_response("답")], origin_alive=FakeQuestionLiveness(False),
        )
        outcome = pipeline.handle(make_ctx())
        assert outcome.ok is True
        assert len(parts["audit"].records) == 1

    def test_posts_as_usual_if_alive(self) -> None:
        pipeline, parts = build_pipeline(
            responses=[ok_response("답")], origin_alive=FakeQuestionLiveness(True),
        )
        pipeline.handle(make_ctx())
        assert parts["publisher"].posted[-1]["text"] == "답"

    def test_confirmation_failure_none_is_raised_not_held(self) -> None:
        """Reading a lookup failure as a deletion throws a good answer away; None posts."""
        pipeline, parts = build_pipeline(
            responses=[ok_response("답")], origin_alive=FakeQuestionLiveness(None),
        )
        pipeline.handle(make_ctx())
        assert parts["publisher"].posted[-1]["text"] == "답"

    def test_posts_as_usual_when_there_is_no_confirmer(self) -> None:
        """With nothing wired in the profile, post as usual without withholding."""
        pipeline, parts = build_pipeline(responses=[ok_response("답")])
        pipeline.handle(make_ctx())
        assert parts["publisher"].posted[-1]["text"] == "답"


class TestFilePostMessageAnswerMerging:
    """When a tool uploaded a file this turn, the answer is merged into that message
    so only one answer remains.
    """

    def test_does_not_post_anew_when_merged(self) -> None:
        merger = FakeToolPostMerge("1700000000.000999")
        pipeline, parts = build_pipeline(
            responses=[ok_response("답")], tool_post_merger=merger,
        )
        outcome = pipeline.handle(make_ctx())
        assert parts["publisher"].posted == []
        assert outcome.posted_ts == "1700000000.000999"
        assert merger.calls and merger.calls[0][3] == "답"

    def test_posts_as_usual_when_there_is_no_message_to_merge(self) -> None:
        pipeline, parts = build_pipeline(
            responses=[ok_response("답")], tool_post_merger=FakeToolPostMerge(None),
        )
        pipeline.handle(make_ctx())
        assert parts["publisher"].posted[-1]["text"] == "답"


def test_flat_reply_channel_passes_flat_true_to_poster():
    pipeline, deps = build_pipeline(
        responses=[ok_response("답변")],
        channels={"C1": ChannelConfig(channel_id="C1", name="피드", flat_reply=True)},
    )
    pipeline.handle(make_ctx(channel="C1"))
    assert deps["publisher"].posted[-1]["flat"] is True


def test_general_channel_passes_flat_false_to_poster():
    pipeline, deps = build_pipeline(
        responses=[ok_response("답변")],
        channels={"C1": ChannelConfig(channel_id="C1", name="잡담", flat_reply=False)},
    )
    pipeline.handle(make_ctx(channel="C1"))
    assert deps["publisher"].posted[-1]["flat"] is False


class TestBlockedToolSelfResolveHook:

    def test_calls_callback_when_session_exists(self, tmp_path: Path) -> None:
        calls: list[tuple] = []
        pipeline, _ = build_pipeline(
            responses=[ok_response(body="답변입니다", session_id="sess-1")],
            tmp_path=tmp_path,
            blocked_selfheal=lambda *a: calls.append(a),
        )
        pipeline.handle(make_ctx())
        assert len(calls) == 1
        engine, session, _workdir, _start, channel, ts = calls[0]
        assert engine == "fake-engine"
        assert session == "sess-1"
        assert channel == "C1"
        assert ts == "1700000001.000100"

    def test_no_callback_means_nothing_happens(self, tmp_path: Path) -> None:
        pipeline, _ = build_pipeline(
            responses=[ok_response(body="답변입니다", session_id="sess-1")], tmp_path=tmp_path,
        )
        assert pipeline.handle(make_ctx()).ok is True


class _RecordingLedger:
    def __init__(self) -> None:
        self.appended: list[dict[str, Any]] = []

    def append(self, channel: str, thread_ts: str, **fields: Any) -> None:
        self.appended.append(fields)

    def render(self, channel: str, thread_ts: str) -> str:
        return ""


class TestUnpostedAnswer:
    """An answer Slack never took must not read as sent in the thread ledger or the archive."""

    def _handle(self, publisher: FakePublisher):
        archive = FakeResponseArchive()
        pipeline, deps = build_pipeline(
            responses=[ok_response("최종 답변")], publisher=publisher, response_archive=archive,
        )
        ledger = _RecordingLedger()
        swap(pipeline, thread_ledger=ledger)
        outcome = pipeline.handle(make_ctx(text="질문입니다"))
        return outcome, archive, ledger, deps["audit"].records[0]

    def test_post_failure_keeps_body_out_of_ledger_and_archive(self) -> None:
        outcome, archive, ledger, record = self._handle(FakePublisher(posted_ts=""))

        assert outcome.ok is True
        assert archive.calls == []
        assert ledger.appended == []
        assert record["posted"] is False

    def test_when_posted_remains_in_ledger_and_archive_and_marks_as_posted(self) -> None:
        outcome, archive, ledger, record = self._handle(FakePublisher())

        assert outcome.ok is True
        assert len(archive.calls) == 1
        assert ledger.appended[0]["answer"] == "최종 답변"
        assert record["posted"] is True


class failing_poster(FakePublisher):
    def __init__(self, failures: list[Exception]) -> None:
        super().__init__()
        self._failures = list(failures)
        self.attempts = 0

    def post_receipt(
        self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False
    ) -> PostReceipt | None:
        self.attempts += 1
        if self._failures:
            raise self._failures.pop(0)
        parent = FakePublisher.post(self, channel, thread_ts, text, rich, flat=flat)
        return PostReceipt(parent_ts=parent, message_ts=self._message_ts, body=text) if parent else None

    def post(
        self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False
    ) -> str | None:
        self.attempts += 1
        if self._failures:
            raise self._failures.pop(0)
        return super().post(channel, thread_ts, text, rich, flat=flat)


class TestPostExceptionIsNotEngineFailure:
    def _handle(self, publisher: FakePublisher, responses: list[EngineResponse] | None = None):
        pipeline, deps = build_pipeline(responses=responses or [ok_response("최종 답변")], publisher=publisher)
        outcome = pipeline.handle(make_ctx(text="질문입니다"))
        return outcome, deps["audit"].records

    def test_posts_again_after_one_failure(self) -> None:
        publisher = failing_poster([SlackError("일시 끊김")])

        outcome, records = self._handle(publisher)

        assert publisher.attempts == 2
        assert outcome.ok is True
        assert outcome.post_failed is False
        assert records[-1]["posted"] is True

    def test_leaves_as_post_failure_and_records_as_successful_turn_if_retry_also_fails(self) -> None:
        publisher = failing_poster([SlackError("끊김"), SlackError("또 끊김")])

        outcome, records = self._handle(publisher)

        assert publisher.attempts == 2
        assert outcome.ok is True
        assert outcome.post_failed is True
        assert "또 끊김" in outcome.failure
        assert len(records) == 1
        assert records[0]["ok"] is True
        assert records[0]["posted"] is False
        assert records[0]["usage"] is not None

    def test_partially_uploaded_post_is_not_reposted(self) -> None:
        publisher = failing_poster([PartialPostError("2/3 에서 끊김", sent=2), SlackError("안 불려야 함")])

        outcome, _ = self._handle(publisher)

        assert publisher.attempts == 1
        assert outcome.post_failed is True

    def test_recorded_as_engine_failure_reason_even_if_failure_guidance_not_posted(self) -> None:
        publisher = failing_poster([SlackError("끊김"), SlackError("또 끊김")])
        failure = fail_response("usage_limit", body="한도에 걸렸습니다", user_facing=True)

        outcome, records = self._handle(publisher, [failure])

        assert publisher.attempts == 2
        assert outcome.ok is False
        assert outcome.failure == "usage_limit"
        assert len(records) == 1
        assert records[0]["failure"] == "usage_limit"
