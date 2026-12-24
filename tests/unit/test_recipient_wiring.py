"""Pipeline wiring for [[RECIPIENT:...]]: forced bot mentions, and silence when the marker is missing."""

from __future__ import annotations

from pathlib import Path

from pipeline_builders import build_pipeline, fail_response, make_ctx, ok_response

from slack_cli_agent.core.markers import missing_recipient_prompt
from slack_cli_agent.engine.tool_selection import ToolAccess


def _is_bot(bots: set[str]):
    return lambda user_id: user_id in bots


class TestBotRecipientMentionEnforcement:
    def test_bot_marker_forces_leading_mention(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="검토했습니다.\n[[RECIPIENT:BOT:UBOT]]")],
            asker_is_bot=_is_bot({"UBOT"}),
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        posted = deps["publisher"].posted[0]["text"]
        assert posted == "<@UBOT> 검토했습니다."
        assert "RECIPIENT" not in posted

    def test_bot_speaker_asker_collapses_to_that_bot_mention(self, tmp_path: Path) -> None:
        # A bot is only notified when mentioned, so ASKER from a bot asker becomes that bot's mention.
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="확인했습니다.\n[[RECIPIENT:ASKER]]")],
            asker_is_bot=_is_bot({"UPEER"}),
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="UPEER"))
        posted = deps["publisher"].posted[0]["text"]
        assert posted == "<@UPEER> 확인했습니다."

    def test_replying_to_bot_speaker_without_marker_mentions_that_bot(self, tmp_path: Path) -> None:
        # A resumed session can drop the marker, so publishing still wakes the asking bot.
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="Dear 마메치님, 시험을 돌리고 있습니다.")],
            asker_is_bot=_is_bot({"UPEER"}),
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="UPEER"))
        posted = deps["publisher"].posted[0]["text"]
        assert posted == "<@UPEER> 시험을 돌리고 있습니다."

    def test_does_not_mention_again_if_bot_speaker_already_mentioned(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="진행합니다. <@UPEER> 결과는 곧 드립니다.")],
            asker_is_bot=_is_bot({"UPEER"}),
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="UPEER"))
        posted = deps["publisher"].posted[0]["text"]
        assert posted.count("<@UPEER>") == 1

    def test_does_not_attach_mention_if_replying_to_human_speaker_without_marker(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="답입니다.")],
            asker_is_bot=_is_bot({"UPEER"}),
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="UHUMAN"))
        posted = deps["publisher"].posted[0]["text"]
        assert "<@" not in posted

    def test_owner_gets_no_mention(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="보고드립니다.\n[[RECIPIENT:OWNER]]")],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        posted = deps["publisher"].posted[0]["text"]
        assert posted == "보고드립니다."
        assert "<@" not in posted


class TestUnmarkedRerequestB1:
    """A markerless reply keeps its body and gets one marker-only retry, then stays silent.

    The retry resumes the same session with no tools so the previous turn's side effects do not repeat.
    """

    def test_no_marker_re_receives_only_marker_without_tools_and_posts_source_body(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[
                ok_response(body="표식 없는 답입니다."),
                ok_response(body="[[RECIPIENT:ASKER]]"),
            ],
            require_recipient=True,
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())
        calls = deps["runner"].calls
        assert len(calls) == 2
        retry = calls[1]
        assert retry.prompt == missing_recipient_prompt()
        assert retry.resume is True
        assert retry.session_id in (calls[0].session_id, "sess-1")
        assert retry.tools.access is ToolAccess.FORBIDDEN
        posted = [p["text"] for p in deps["publisher"].posted]
        assert posted == ["표식 없는 답입니다."]
        assert outcome.silent is False
        retry_rows = [i for i in deps["audit"].incidents if i["kind"] == "missing_recipient_retry"]
        assert len(retry_rows) == 1
        assert retry_rows[0]["recovered"] is True

    def test_a_rerequest_with_a_changed_body_posts_only_the_original_text(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[
                ok_response(body="원래 답입니다."),
                ok_response(body="새로 쓴 다른 답입니다.\n[[RECIPIENT:OWNER]]"),
            ],
            require_recipient=True,
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        assert [p["text"] for p in deps["publisher"].posted] == ["원래 답입니다."]

    def test_silent_and_leaves_in_audit_when_no_marker_even_on_rerequest(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[
                ok_response(body="표식 없는 답입니다."),
                ok_response(body="여전히 표식이 없습니다."),
            ],
            require_recipient=True,
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())
        assert len(deps["runner"].calls) == 2
        assert deps["publisher"].posted == []
        assert outcome.ok is True
        assert outcome.silent is True
        kinds = [i["kind"] for i in deps["audit"].incidents]
        assert "missing_recipient" in kinds
        retry_rows = [i for i in deps["audit"].incidents if i["kind"] == "missing_recipient_retry"]
        assert retry_rows and retry_rows[0]["recovered"] is False

    def test_a_rerequest_mixing_two_recipients_goes_silent(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[
                ok_response(body="표식 없는 답입니다."),
                ok_response(body="[[RECIPIENT:ASKER]]\n[[RECIPIENT:OWNER]]"),
            ],
            require_recipient=True,
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())
        assert deps["publisher"].posted == []
        assert outcome.silent is True

    def test_a_rerequest_choosing_silence_goes_silent(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[
                ok_response(body="표식 없는 답입니다."),
                ok_response(body="[[침묵]]"),
            ],
            require_recipient=True,
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())
        assert deps["publisher"].posted == []
        assert outcome.silent is True

    def test_silent_when_rerequest_engine_fails(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="표식 없는 답입니다."), fail_response()],
            require_recipient=True,
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())
        assert deps["publisher"].posted == []
        assert outcome.silent is True
        assert outcome.ok is True

    def test_flat_channel_also_silent_without_guidance_text(self, tmp_path: Path) -> None:
        from slack_cli_agent.config.channel import ChannelConfig

        pipeline, deps = build_pipeline(
            responses=[ok_response(body="표식 없는 답입니다."), ok_response(body="표식 없음")],
            require_recipient=True,
            channels={"C1": ChannelConfig(channel_id="C1", name="피드", flat_reply=True)},
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(channel="C1"))
        assert deps["publisher"].posted == []

    def test_no_rerequest_when_the_marker_is_present(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="보고드립니다.\n[[RECIPIENT:OWNER]]")],
            require_recipient=True,
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        assert len(deps["runner"].calls) == 1
        assert deps["publisher"].posted[0]["text"] == "보고드립니다."

    def test_posts_without_rerequest_when_the_flag_is_off_even_without_the_marker(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="표식 없는 답입니다.")],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        assert len(deps["runner"].calls) == 1
        assert deps["publisher"].posted[0]["text"] == "표식 없는 답입니다."
        kinds = [i["kind"] for i in deps["audit"].incidents]
        assert "missing_recipient" not in kinds

    def test_silent_when_bot_marker_of_rerequest_is_not_a_bot(self, tmp_path: Path) -> None:
        # BOT:<id> for a non-bot id resolves to None; silence beats mentioning the wrong user.
        pipeline, deps = build_pipeline(
            responses=[
                ok_response(body="검토했습니다.\n[[RECIPIENT:BOT:UHUMAN]]"),
                ok_response(body="[[RECIPIENT:BOT:UHUMAN]]"),
            ],
            asker_is_bot=_is_bot(set()),
            require_recipient=True,
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx())
        assert deps["publisher"].posted == []
        assert outcome.silent is True

    def test_a_rerequest_with_a_bot_marker_forces_that_bots_mention(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[
                ok_response(body="검토했습니다."),
                ok_response(body="[[RECIPIENT:BOT:UBOT]]"),
            ],
            asker_is_bot=_is_bot({"UBOT"}),
            require_recipient=True,
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        assert deps["publisher"].posted[0]["text"] == "<@UBOT> 검토했습니다."


    def test_an_unresolved_marker_is_erased_and_the_re_request_marker_is_used(self, tmp_path: Path) -> None:
        # A marker left over from the first reply would be re-read instead of the retry's choice.
        pipeline, deps = build_pipeline(
            responses=[
                ok_response(body="검토했습니다.\n[[RECIPIENT:BOT:UHUMAN]]"),
                ok_response(body="[[RECIPIENT:OWNER]]"),
            ],
            asker_is_bot=_is_bot(set()),
            require_recipient=True,
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx())
        assert [p["text"] for p in deps["publisher"].posted] == ["검토했습니다."]

    def test_on_an_alternate_engine_turn_it_stays_silent_without_re_requesting(self, tmp_path: Path) -> None:
        # The fallback engine opens a fresh session each time, so it cannot re-pick a marker.
        from dataclasses import replace
        from types import SimpleNamespace

        pipeline, deps = build_pipeline(
            responses=[replace(ok_response(body="표식 없는 답입니다."), engine="codex")],
            require_recipient=True,
            tmp_path=tmp_path,
        )
        pipeline._engine.secondary = SimpleNamespace(name="codex")
        outcome = pipeline.handle(make_ctx())
        assert len(deps["runner"].calls) == 1
        assert deps["publisher"].posted == []
        assert outcome.silent is True


class TestApplicationWiringJ11:
    """require_recipient worked in the pipeline but Application never passed it, so it was always off."""

    def test_config_on_reaches_the_pipeline(self, tmp_path: Path) -> None:
        from test_application import FakeSlackClient, write_profile

        from slack_cli_agent.core.application import Application

        profile = write_profile(tmp_path, settings={"require_recipient": True})
        app = Application(profile, FakeSlackClient())
        assert app.pipeline()._reply._require_recipient is True

    def test_pipeline_is_on_without_config(self, tmp_path: Path) -> None:
        # The persona always demands a marker (RECIPIENT_RULE), so the default is on.
        from test_application import FakeSlackClient, write_profile

        from slack_cli_agent.core.application import Application

        profile = write_profile(tmp_path)
        app = Application(profile, FakeSlackClient())
        assert app.pipeline()._reply._require_recipient is True

    def test_can_be_turned_off_by_config(self, tmp_path: Path) -> None:
        from test_application import FakeSlackClient, write_profile

        from slack_cli_agent.core.application import Application

        profile = write_profile(tmp_path, settings={"require_recipient": False})
        app = Application(profile, FakeSlackClient())
        assert app.pipeline()._reply._require_recipient is False


class TestOwnerTurnUnmarkedFallback:
    """On an owner turn ASKER is the owner, so a still-markerless reply is posted instead of dropped."""

    def test_posts_original_text_to_owner_when_no_marker_even_on_rerequest(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[
                ok_response(body="표식 없는 답입니다."),
                fail_response(),
            ],
            require_recipient=True,
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx(user="UOWNER"))
        assert [p["text"] for p in deps["publisher"].posted] == ["표식 없는 답입니다."]
        assert outcome.silent is False
        rows = [i for i in deps["audit"].incidents if i["kind"] == "missing_recipient_retry"]
        assert rows[-1]["tag"] == "owner_fallback"
        assert rows[-1]["recovered"] is True

    def test_stays_silent_as_is_if_not_owner(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="표식 없는 답입니다."), fail_response()],
            require_recipient=True,
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx(user="U1"))
        assert deps["publisher"].posted == []
        assert outcome.silent is True

    def test_no_fallback_if_body_is_only_markers(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response(body="[[RECIPIENT:BOT:UNOTBOT]]"), fail_response()],
            require_recipient=True,
            tmp_path=tmp_path,
        )
        outcome = pipeline.handle(make_ctx(user="UOWNER"))
        assert deps["publisher"].posted == []
        assert outcome.silent is True
