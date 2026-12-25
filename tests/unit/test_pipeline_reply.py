"""The answer before it is posted: control tags, guards, silence and the late-addendum check."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pipeline_builders import (
    FakeAwaiting,
    FakeLateAddendum,
    FakePublisher,
    FakeWatchQueue,
    _RequestsRerunOnce,
    build_pipeline,
    fail_response,
    make_ctx,
    ok_response,
)

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.guard.base import GuardContext, GuardResult, OutputGuard, RerunRequest
from slack_cli_agent.guard.mentions import AddresseeGuard
from slack_cli_agent.guard.rewrite import RewriteLossGuard
from slack_cli_agent.guard.watch import WatchPromiseGuard
from slack_cli_agent.observability.audit import IncidentKind
from slack_cli_agent.prompt.sections import SILENT_MARK


class _AlwaysChanges(OutputGuard):
    name = "always_changes"

    def apply(self, body: str, ctx: GuardContext) -> GuardResult:
        return GuardResult(body=body + " (보정됨)", changed=True, detail={"added": True})


class _NeverChanges(OutputGuard):
    name = "never_changes"

    def apply(self, body: str, ctx: GuardContext) -> GuardResult:
        return GuardResult(body=body, changed=False)


class _AlwaysRerun(OutputGuard):
    """Always requests a rerun, whatever is_rewrite_retry says.

    Only for checking that the retry limit comes from the pipeline's structure and
    not from the guard — a real guard is not written this way.
    """

    name = "always_rerun"

    def apply(self, body: str, ctx: GuardContext) -> GuardResult:
        return GuardResult(
            body=body, changed=False,
            rerun=RerunRequest(reason="계속 다시 써라", rewrite_prompt="또 다시 써라", guard_name=self.name),
        )


class TestAskMarker:
    """[[ASK]] marker handling: strip it before posting and record the awaiting state."""

    def test_strips_ask_marker_and_records_answer_standby(self, tmp_path: Path) -> None:
        awaiting = FakeAwaiting()
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="확인했습니다.\n[[ASK]]")],
            tmp_path=tmp_path, awaiting=awaiting,
        )
        pipeline.handle(make_ctx())
        assert "[[ASK]]" not in deps["publisher"].posted[0]["text"]
        assert deps["publisher"].posted[0]["text"] == "확인했습니다."
        # Awaiting keeps the thread open for a short follow-up approval.
        assert awaiting.calls[-1] == ("C1", "1700000001.000100", True)

    def test_declarative_approval_request_is_also_recorded_as_standby(self, tmp_path: Path) -> None:
        """No marker needed: asked_back wording alone marks the thread awaiting."""
        awaiting = FakeAwaiting()
        pipeline, _ = build_pipeline(
            responses=[ok_response(body="진행할지 말씀 주시면 그때 실행하겠습니다.")],
            tmp_path=tmp_path, awaiting=awaiting,
        )
        pipeline.handle(make_ctx())
        assert awaiting.calls[-1] == ("C1", "1700000001.000100", True)

    def test_clears_standby_when_there_is_neither_marker_nor_question(self, tmp_path: Path) -> None:
        awaiting = FakeAwaiting()
        pipeline, _ = build_pipeline(
            responses=[ok_response(body="그냥 평범한 답변입니다.")],
            tmp_path=tmp_path, awaiting=awaiting,
        )
        pipeline.handle(make_ctx())
        assert awaiting.calls[-1] == ("C1", "1700000001.000100", False)


class TestGuardRerun:
    def test_rerun_request_leads_to_an_engine_recall(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="원본"), ok_response(body="다시 쓴 답")],
            guards=[_RequestsRerunOnce()],
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is True
        assert len(deps["runner"].calls) == 2
        assert deps["publisher"].posted[0]["text"] == "다시 쓴 답"

    def test_a_silent_rewrite_keeps_the_earlier_answer_as_is(self, tmp_path: Path) -> None:
        """A rewrite that comes back silent is not a rewrite. Keep the earlier answer
        instead of sending the silence marker.
        """
        from slack_cli_agent.prompt.sections import SILENT_MARK

        pipeline, deps = build_pipeline(
            responses=[
                ok_response(body="원본"),
                ok_response(body=f"{SILENT_MARK} 답할 것이 없습니다"),
            ],
            guards=[_RequestsRerunOnce()],
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is True
        assert deps["publisher"].posted[0]["text"] == "원본"

    def test_a_recall_is_allowed_once_and_the_second_runs_as_is_rewrite_retry(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="원본"), ok_response(body="한 번 더 쓴 답")],
            guards=[_AlwaysRerun()],
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is True
        assert len(deps["runner"].calls) == 2
        assert deps["publisher"].posted[0]["text"] == "한 번 더 쓴 답"

    def test_when_a_guard_changes_the_body_the_changed_body_goes_up(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="원본 답변")],
            guards=[_AlwaysChanges()],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        posted = deps["publisher"].posted[0]["text"]
        assert posted == "원본 답변 (보정됨)"
        assert posted != "원본 답변"

    def test_when_a_guard_does_not_change_it_the_source_goes_up_as_is(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="원본 답변")],
            guards=[_NeverChanges()],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert deps["publisher"].posted[0]["text"] == "원본 답변"


class TestSilence:
    def test_if_decided_not_to_respond_it_is_silent_and_nothing_is_sent(self, tmp_path: Path) -> None:
        from slack_cli_agent.prompt.sections import SILENT_MARK

        pipeline, deps = build_pipeline(
            responses=[ok_response(body=SILENT_MARK)], tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.ok is True
        assert outcome.silent is True
        assert outcome.posted_ts == ""
        assert not deps["publisher"].posted

    def test_silence_even_with_characters_attached_after_the_marker(self, tmp_path: Path) -> None:
        """is_silent matches by prefix: models sometimes append a reason after the marker,
        and an exact match would send that reason to the channel.
        """
        from slack_cli_agent.prompt.sections import SILENT_MARK

        pipeline, deps = build_pipeline(
            responses=[ok_response(body=f"{SILENT_MARK} 부를 이유가 없어 보입니다")],
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.silent is True
        assert not deps["publisher"].posted

    def test_silence_even_with_whitespace_before_the_marker(self, tmp_path: Path) -> None:
        from slack_cli_agent.prompt.sections import SILENT_MARK

        pipeline, deps = build_pipeline(
            responses=[ok_response(body=f"\n\n  {SILENT_MARK}\n")], tmp_path=tmp_path,
        )

        assert pipeline.handle(make_ctx()).silent is True
        assert not deps["publisher"].posted

    def test_marker_in_the_middle_of_the_body_is_not_silence(self, tmp_path: Path) -> None:
        """An answer that quotes the marker to explain it must not be swallowed."""
        from slack_cli_agent.prompt.sections import SILENT_MARK

        pipeline, deps = build_pipeline(
            responses=[ok_response(body=f"답하지 않을 때는 {SILENT_MARK} 를 씁니다")],
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert outcome.silent is False
        assert deps["publisher"].posted

    def test_silence_is_reported_as_result_not_marker(self, tmp_path: Path) -> None:
        from slack_cli_agent.prompt.sections import SILENT_MARK

        pipeline, deps = build_pipeline(
            responses=[ok_response(body=SILENT_MARK)], tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())

        assert "silent" not in [name for name, _channel, _ts in deps["reactions"].events]
        assert outcome.silent is True

    def test_silence_is_also_left_in_audit(self, tmp_path: Path) -> None:
        from slack_cli_agent.prompt.sections import SILENT_MARK

        pipeline, deps = build_pipeline(
            responses=[ok_response(body=SILENT_MARK)], tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert len(deps["audit"].records) == 1
        assert deps["audit"].records[0]["ok"] is True

    def test_silence_is_recorded_separately_as_event_category_too(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body=SILENT_MARK)], tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert any(i["kind"] == IncidentKind.SILENT for i in deps["audit"].incidents)


class TestGuardIncidentRecord:
    """Guard findings must reach the audit log too.

    guard/pipeline.py returns only what changed, in details; writing that to the
    audit log is the caller's job, as the guard/base.py docstring states.
    """

    def test_calling_wrong_person_is_recorded_as_wrong_addressee(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="<@UOTHER> 님 안녕하세요")],
            guards=[AddresseeGuard()],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert any(
            i["kind"] == IncidentKind.WRONG_ADDRESSEE and i["wrong_target"] == "UOTHER"
            for i in deps["audit"].incidents
        )

    def test_if_nothing_changed_wrong_addressee_is_not_recorded(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="안녕하세요")],
            guards=[AddresseeGuard()],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert not any(i["kind"] == IncidentKind.WRONG_ADDRESSEE for i in deps["audit"].incidents)

    def test_person_called_by_request_is_neither_deleted_nor_recorded(self, tmp_path: Path) -> None:
        """The pipeline hands the request body to the guard."""
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="<@UOTHER> 님 안녕하세요")],
            guards=[AddresseeGuard()],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(text="<@UOTHER> 님께 인사 전해 줘"))

        assert not any(i["kind"] == IncidentKind.WRONG_ADDRESSEE for i in deps["audit"].incidents)
        assert any("<@UOTHER>" in p["text"] for p in deps["publisher"].posted)

    def test_a_rewrite_much_shorter_than_the_earlier_answer_is_recorded_as_rewrite_loss(self, tmp_path: Path) -> None:
        long_first = "본문 " * 100
        checker = FakeLateAddendum("새 말", "1700000009.000000")
        pipeline, deps = build_pipeline(
            responses=[ok_response(long_first), ok_response("짧은 답")],
            guards=[RewriteLossGuard(RuntimeSettings())],
            late_addendum=checker,
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert any(i["kind"] == IncidentKind.REWRITE_LOSS for i in deps["audit"].incidents)


    def test_figurative_correction_is_recorded_as_figurative_fix(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard.figurative import FigurativeGuard

        body = "이번 배치는 정산 파이프라인과 맞닿은 지점에서 실패했습니다. " * 3
        settings = RuntimeSettings().override({"figurative_check": True})
        guard = FigurativeGuard(settings, is_chat=lambda _c: False,
                                corrector=lambda text, *, work: {
                                    "changed": True, "fixes": [{"before": "맞닿은", "after": "연결된"}]})
        pipeline, deps = build_pipeline(
            responses=[ok_response(body)], guards=[guard], tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert any(i["kind"] == IncidentKind.FIGURATIVE_FIX for i in deps["audit"].incidents)


    def test_post_publish_correction_posts_first_then_updates_with_corrected_body(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard.figurative import FigurativeGuard

        body = "이번 배치는 정산 파이프라인과 맞닿은 지점에서 실패했습니다. " * 3
        settings = RuntimeSettings().override({"figurative_check": True})
        guard = FigurativeGuard(settings, is_chat=lambda _c: False,
                                corrector=lambda text, *, work: {
                                    "changed": True, "fixes": [{"before": "맞닿은", "after": "연결된"}]})
        pipeline, deps = build_pipeline(
            responses=[ok_response(body)], post_corrector=guard, tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        publisher = deps["publisher"]
        assert "맞닿은" in publisher.posted[0]["text"]
        assert publisher.updated[0]["ts"] == "1700000000.000900"
        assert "연결된" in publisher.updated[0]["text"] and "맞닿은" not in publisher.updated[0]["text"]
        fix = [i for i in deps["audit"].incidents if i["kind"] == IncidentKind.FIGURATIVE_FIX]
        assert fix and fix[0]["after_post"] is True

    def test_guard_does_not_call_corrector_when_stop_hook_verdict_exists(self, tmp_path: Path) -> None:
        # guard/figurative.Precompute writes the verdict beside verify.
        import json as _json

        from slack_cli_agent.guard.figurative import OUT_ENV, FigurativeGuard, body_key

        body = "이번 배치는 정산 파이프라인과 맞닿은 지점에서 실패했습니다. " * 3
        out = tmp_path / "fig.json"
        out.write_text(_json.dumps({"key": body_key(body), "mode": "work", "verdict": {
            "changed": True, "fixes": [{"before": "맞닿은", "after": "연결된"}]}}), encoding="utf-8")
        calls: list[str] = []
        settings = RuntimeSettings().override({"figurative_check": True})

        def corrector(text: str, *, work: Any) -> dict[str, Any]:
            calls.append(text)
            return {"changed": False}

        guard = FigurativeGuard(settings, is_chat=lambda _c: False, corrector=corrector)
        pipeline, deps = build_pipeline(
            responses=[ok_response(body)], guards=[guard], tmp_path=tmp_path,
            figurative_env=lambda config: {OUT_ENV: str(out)},
        )
        pipeline.handle(make_ctx())

        assert deps["runner"].calls[0].engine_env[OUT_ENV] == str(out)
        assert calls == [] and not out.exists()
        assert "연결된" in deps["publisher"].posted[0]["text"]
        fix = [i for i in deps["audit"].incidents if i["kind"] == IncidentKind.FIGURATIVE_FIX]
        assert fix and fix[0]["source"] == "stop_hook"

    def test_post_publish_correction_does_not_fix_multi_fragment_reply(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard.figurative import FigurativeGuard

        body = "이번 배치는 정산 파이프라인과 맞닿은 지점에서 실패했습니다. " * 3
        settings = RuntimeSettings().override({"figurative_check": True})
        calls: list[str] = []

        def corrector(text: str, *, work: Any) -> dict[str, Any]:
            calls.append(text)
            return {"changed": False}

        guard = FigurativeGuard(settings, is_chat=lambda _c: False, corrector=corrector)
        pipeline, deps = build_pipeline(
            responses=[ok_response(body)], post_corrector=guard, tmp_path=tmp_path,
            publisher=FakePublisher(message_ts=("1.1", "1.2")),
        )
        pipeline.handle(make_ctx())

        assert calls == [] and deps["publisher"].updated == []


class TestMentionTable:
    def test_table_returned_by_mention_table_goes_into_guardcontext(self, tmp_path: Path) -> None:
        captured: list[GuardContext] = []

        class _CapturesCtx(OutputGuard):
            name = "captures_ctx"

            def apply(self, body: str, ctx: GuardContext) -> GuardResult:
                captured.append(ctx)
                return GuardResult(body=body, changed=False)

        pipeline, _deps = build_pipeline(
            responses=[ok_response(body="원본")],
            guards=[_CapturesCtx()],
            mention_table=lambda: {"길동": "U1"},
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert captured[0].mention_names == {"길동": "U1"}

    def test_without_mention_table_it_is_an_empty_dict(self, tmp_path: Path) -> None:
        captured: list[GuardContext] = []

        class _CapturesCtx(OutputGuard):
            name = "captures_ctx"

            def apply(self, body: str, ctx: GuardContext) -> GuardResult:
                captured.append(ctx)
                return GuardResult(body=body, changed=False)

        pipeline, _deps = build_pipeline(
            responses=[ok_response(body="원본")],
            guards=[_CapturesCtx()],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert captured[0].mention_names == {}

    def test_table_stays_as_is_in_guardcontext_of_retry_path_too(self, tmp_path: Path) -> None:
        captured: list[GuardContext] = []

        class _CapturesAndReruns(OutputGuard):
            """Requests a rerun on the first run and records the context on the retry."""

            name = "captures_and_reruns"

            def apply(self, body: str, ctx: GuardContext) -> GuardResult:
                captured.append(ctx)
                if ctx.is_rewrite_retry:
                    return GuardResult(body=body, changed=False)
                return GuardResult(
                    body=body, changed=False,
                    rerun=RerunRequest(reason="다시 써야 한다", rewrite_prompt="다시 써라", guard_name=self.name),
                )

        pipeline, _deps = build_pipeline(
            responses=[ok_response(body="원본"), ok_response(body="다시 쓴 답")],
            guards=[_CapturesAndReruns()],
            mention_table=lambda: {"길동": "U1"},
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert len(captured) == 2
        assert captured[0].mention_names == {"길동": "U1"}
        assert captured[1].mention_names == {"길동": "U1"}
        assert captured[1].is_rewrite_retry is True


class TestPreSendReconfirmation:
    """Are messages added while the answer was built folded in and answered again?

    Without that, a result that answers a question already moved past goes up.
    """

    def test_runs_again_and_posts_that_answer_if_new_words(self) -> None:
        checker = FakeLateAddendum("[10:00:00 갑]\n하나 더 봐 주십시오", "1700000009.000000")
        pipeline, parts = build_pipeline(
            responses=[ok_response("첫 답"), ok_response("반영한 답")],
            late_addendum=checker,
        )
        pipeline.handle(make_ctx())
        assert parts["publisher"].posted[-1]["text"] == "반영한 답"

    def test_does_not_run_again_if_no_new_words(self) -> None:
        pipeline, parts = build_pipeline(
            responses=[ok_response("첫 답")], late_addendum=FakeLateAddendum(),
        )
        pipeline.handle(make_ctx())
        assert len(parts["runner"].calls) == 1

    def test_if_the_applied_copy_is_silent_the_first_answer_is_posted_as_is(self) -> None:
        """If the rerun that folds the new message in comes back silent, the first answer
        is already built, so post it and do not send the marker.
        """
        from slack_cli_agent.prompt.sections import SILENT_MARK

        checker = FakeLateAddendum("새 말", "1700000009.000000")
        pipeline, parts = build_pipeline(
            responses=[ok_response("첫 답"), ok_response(f"{SILENT_MARK} 덧붙일 것이 없습니다")],
            late_addendum=checker,
        )
        pipeline.handle(make_ctx())
        assert parts["publisher"].posted[-1]["text"] == "첫 답"

    def test_reflecting_new_words_is_recorded_as_late_addendum(self) -> None:
        checker = FakeLateAddendum("새 말", "1700000009.000000")
        pipeline, parts = build_pipeline(
            responses=[ok_response("첫 답"), ok_response("반영한 답")],
            late_addendum=checker,
        )
        pipeline.handle(make_ctx())
        assert any(
            i["kind"] == IncidentKind.LATE_ADDENDUM and i["ok"] is True
            for i in parts["audit"].incidents
        )

    def test_even_if_the_re_execution_fails_the_attempt_itself_is_recorded(self) -> None:
        checker = FakeLateAddendum("새 말", "1700000009.000000")
        pipeline, parts = build_pipeline(
            responses=[ok_response("첫 답"), fail_response()],
            late_addendum=checker,
        )
        pipeline.handle(make_ctx())
        assert any(
            i["kind"] == IncidentKind.LATE_ADDENDUM and i["ok"] is False
            for i in parts["audit"].incidents
        )

    def test_late_addendum_not_recorded_if_no_new_words(self) -> None:
        pipeline, parts = build_pipeline(
            responses=[ok_response("첫 답")], late_addendum=FakeLateAddendum(),
        )
        pipeline.handle(make_ctx())
        assert not any(i["kind"] == IncidentKind.LATE_ADDENDUM for i in parts["audit"].incidents)

    def test_leaves_digestion_record_only_when_adopted(self) -> None:
        from slack_cli_agent.slack.late_addendum import ThreadConsumption

        consumption = ThreadConsumption()
        checker = FakeLateAddendum("새 말", "1700000009.000000")
        pipeline, _ = build_pipeline(
            responses=[ok_response("첫 답"), ok_response("반영한 답")],
            late_addendum=checker, consumption=consumption,
        )
        ctx = make_ctx()
        pipeline.handle(ctx)
        assert consumption.covers(ctx.channel, "1700000009.000000")

    def test_if_the_re_execution_fails_the_earlier_response_is_posted_and_no_record_is_left(self) -> None:
        from slack_cli_agent.slack.late_addendum import ThreadConsumption

        consumption = ThreadConsumption()
        checker = FakeLateAddendum("새 말", "1700000009.000000")
        pipeline, parts = build_pipeline(
            responses=[ok_response("첫 답"), fail_response()],
            late_addendum=checker, consumption=consumption,
        )
        ctx = make_ctx()
        pipeline.handle(ctx)
        assert parts["publisher"].posted[-1]["text"] == "첫 답"
        assert not consumption.covers(ctx.channel, "1700000009.000000")


class TestClosingAnswer:
    """A reply whose first line starts with the closing keyword closes the thread."""

    def test_a_closing_answer_releases_the_watch_and_approval_standby(self, tmp_path: Path) -> None:
        queue = FakeWatchQueue()
        awaiting = FakeAwaiting()
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="종결.\n\n모두 반영됐습니다.")],
            guards=[WatchPromiseGuard()], watch_queue=queue, awaiting=awaiting, tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert queue.closed == [("C1", "1700000001.000100")]
        assert awaiting.calls[-1] == ("C1", "1700000001.000100", False)
        assert ("done", "C1", "1700000005.000500") in deps["reactions"].events
        assert queue.enqueued == []

    def test_closing_answer_with_watch_and_ask_drops_tag_and_records_in_audit(self, tmp_path: Path) -> None:
        queue = FakeWatchQueue()
        awaiting = FakeAwaiting()
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="종결.\n[[ASK]]\n\n끝\n\n[[WATCH: 배포 완료 여부]]")],
            guards=[WatchPromiseGuard()], watch_queue=queue, awaiting=awaiting, tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        text = deps["publisher"].posted[0]["text"]
        assert "[[ASK]]" not in text and "[[WATCH" not in text
        assert queue.enqueued == []
        assert awaiting.calls[-1][2] is False
        conflict = [i for i in deps["audit"].incidents if i["kind"] == "closing_tag_conflict"]
        assert conflict and conflict[0]["ask"] is True and "배포 완료" in conflict[0]["watch"]

    def test_an_unclosed_answer_is_not_touched(self, tmp_path: Path) -> None:
        queue = FakeWatchQueue()
        pipeline, _deps = build_pipeline(
            responses=[
                ok_response(body="진행 중입니다. 배포는 18:00 쯤 끝날 예정입니다.\n\n남음\n\n[[WATCH: 배포 완료 여부]]")
            ],
            guards=[WatchPromiseGuard()], watch_queue=queue, tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())

        assert queue.closed == []
        assert [e["condition"] for e in queue.enqueued] == ["배포 완료 여부"]
