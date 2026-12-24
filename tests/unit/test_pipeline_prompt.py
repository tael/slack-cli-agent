"""Prompt assembly of a turn: who speaks, what is attached, and what the engine request carries."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pipeline_builders import (
    FakeComposer,
    build_pipeline,
    fail_response,
    make_ctx,
    ok_response,
)

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.slack.policy import addresses_someone_else


class TestSpeakerDisplayName:
    def test_name_returned_by_name_resolver_goes_into_asker_name(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response()],
            name_resolver=lambda user_id: "홍길동",
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="U1"))

        composed_ctx = deps["composer"].contexts[0]
        assert composed_ctx.asker_name == "홍길동"

    def test_blank_string_from_name_resolver_falls_back_to_ctx_user(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response()],
            name_resolver=lambda user_id: "",
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="U1"))

        composed_ctx = deps["composer"].contexts[0]
        assert composed_ctx.asker_name == "U1"

    def test_without_name_resolver_ctx_user_goes_in_as_before(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1"))

        composed_ctx = deps["composer"].contexts[0]
        assert composed_ctx.asker_name == "U1"

    def test_owner_request_gives_both_empty_strings_regardless_of_name_resolver(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response()],
            name_resolver=lambda user_id: "홍길동",
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="UOWNER"))

        composed_ctx = deps["composer"].contexts[0]
        assert composed_ctx.asker_name == ""
        assert composed_ctx.asker_id == ""

    def test_asker_id_is_always_ctx_user_and_not_changed_to_name(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response()],
            name_resolver=lambda user_id: "홍길동",
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="U1"))

        composed_ctx = deps["composer"].contexts[0]
        assert composed_ctx.asker_id == "U1"


class TestWhetherSpeakerIsBotWiring:
    """Checks that the asker_is_bot callback reaches the bot branch. AskerSection
    rendering itself is covered in test_bot_interaction.
    """

    def test_asker_is_bot_is_true_if_speaker_is_bot(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response()],
            asker_is_bot=lambda user_id: user_id == "UBOT",
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="UBOT"))

        composed_ctx = deps["composer"].contexts[0]
        assert composed_ctx.asker_is_bot is True

    def test_false_if_speaker_is_human(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response()],
            asker_is_bot=lambda user_id: False,
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="U1"))

        composed_ctx = deps["composer"].contexts[0]
        assert composed_ctx.asker_is_bot is False

    def test_owner_is_always_false_without_lookup(self, tmp_path: Path) -> None:
        """The owner is a person by definition — a callback returning True must not
        divert to the bot branch.
        """
        calls: list[str] = []

        def _always_bot(user_id: str) -> bool:
            calls.append(user_id)
            return True

        pipeline, deps = build_pipeline(
            responses=[ok_response()],
            asker_is_bot=_always_bot,
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="UOWNER"))

        composed_ctx = deps["composer"].contexts[0]
        assert composed_ctx.asker_is_bot is False
        assert calls == []

    def test_no_callback_given_default_value_is_false(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1"))

        composed_ctx = deps["composer"].contexts[0]
        assert composed_ctx.asker_is_bot is False


class TestPeoplePresentTogether:
    """Does the participant list actually reach the prompt?

    The section and the extractor exist, but if the pipeline does not fill
    `people` that part appears in no request.
    """

    def test_puts_participants_in_the_prompt_context(self) -> None:
        pipeline, parts = build_pipeline(
            responses=[ok_response()],
            participants=lambda channel, thread_ts: (("갑", "<@U1>"), ("을", "<@U2>")),
        )
        pipeline.handle(make_ctx())
        assert parts["composer"].contexts[0].people == (("갑", "<@U1>"), ("을", "<@U2>"))

    def test_no_extractor_gives_empty_list(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response()])
        pipeline.handle(make_ctx())
        assert parts["composer"].contexts[0].people == ()


class TestLinkedThread:
    """Does the thread behind a Slack link in the body reach the request prompt?

    It has to be the request prompt, not the system prompt: codex sends no system
    prompt on a resume, so there it would vanish from the second request on.
    """

    def test_the_linked_thread_is_attached_to_the_request_prompt(self) -> None:
        pipeline, parts = build_pipeline(
            responses=[ok_response()],
            linked_threads=lambda *_: "----- 링크된 스레드 : 테스트 -----",
        )
        pipeline.handle(make_ctx())
        assert "----- 링크된 스레드 : 테스트 -----" in parts["runner"].calls[0].prompt

    def test_a_lookup_exception_does_not_block_the_request(self) -> None:
        def raises(text: str, self_channel: str, attachments: Any, as_owner: bool, self_thread: str) -> str:
            raise RuntimeError("조회 실패")

        pipeline, parts = build_pipeline(responses=[ok_response()], linked_threads=raises)
        pipeline.handle(make_ctx())
        assert parts["runner"].calls[0].prompt

    def test_passes_context_unfurl_attachments_to_link_lookup_callback(self) -> None:
        """A live fetch fails for a channel the bot was never invited to, so the preview
        attachment the event carried is passed through to restore the body.
        """
        received: dict[str, Any] = {}

        def record(text: str, self_channel: str, attachments: Any, as_owner: bool, self_thread: str) -> str:
            received["attachments"] = attachments
            return ""

        pipeline, _ = build_pipeline(responses=[ok_response()], linked_threads=record)
        att = ({"from_url": "https://x", "text": "본문"},)
        pipeline.handle(make_ctx(unfurl_attachments=att))
        assert received["attachments"] == att

    def test_no_extractor_attaches_nothing(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response()])
        pipeline.handle(make_ctx())
        assert "링크된 스레드" not in parts["runner"].calls[0].prompt

    @pytest.mark.parametrize(
        ("user", "expected"),
        [("UOWNER", True), ("U_OTHER", False), ("", False)],
    )
    def test_enables_user_session_reading_only_for_owner_turns(self, user: str, expected: bool) -> None:
        """User-session reading is only for the profile owner_user_id's own turn;
        controller_user_ids are GENERAL and do not use the owner's private session.
        """
        received: list[bool] = []

        def record(text: str, self_channel: str, attachments: Any, as_owner: bool, self_thread: str) -> str:
            received.append(as_owner)
            return ""

        pipeline, _ = build_pipeline(responses=[ok_response()], linked_threads=record)
        pipeline.handle(make_ctx(user=user))
        assert received == [expected]


class TestLightContextChannel:
    """light_context channels run non-owner turns in a light workdir without domain
    knowledge; the owner always gets the full workdir.

    light_workdir is an org-level value, so when it is unset the feature stays off
    and the full workdir is used.
    """

    def _channels(self, tmp_path: Path, **over: Any) -> dict[str, ChannelConfig]:
        base: dict[str, Any] = {"channel_id": "C1", "name": "c1", "light_context": True}
        base.update(over)
        return {"C1": ChannelConfig(**base)}

    def test_non_owner_runs_in_light_slot(self, tmp_path: Path) -> None:
        light = tmp_path / "light"
        default = tmp_path / "work"
        pipeline, parts = build_pipeline(
            responses=[ok_response()],
            channels=self._channels(tmp_path),
            default_workdir=default,
            light_workdir=light,
        )
        pipeline.handle(make_ctx(user="U1"))
        assert parts["runner"].calls[0].workdir == light.resolve()

    def test_owner_uses_full_slot_even_in_light_context_channel(self, tmp_path: Path) -> None:
        light = tmp_path / "light"
        default = tmp_path / "work"
        pipeline, parts = build_pipeline(
            responses=[ok_response()],
            channels=self._channels(tmp_path),
            default_workdir=default,
            light_workdir=light,
        )
        pipeline.handle(make_ctx(user="UOWNER"))
        assert parts["runner"].calls[0].workdir == default.resolve()

    def test_unset_light_workdir_gives_the_full_slot_even_to_non_owner(self, tmp_path: Path) -> None:
        default = tmp_path / "work"
        pipeline, parts = build_pipeline(
            responses=[ok_response()],
            channels=self._channels(tmp_path),
            default_workdir=default,
        )
        pipeline.handle(make_ctx(user="U1"))
        assert parts["runner"].calls[0].workdir == default.resolve()

    def test_channel_without_light_context_gets_the_full_slot_even_for_non_owner(self, tmp_path: Path) -> None:
        light = tmp_path / "light"
        default = tmp_path / "work"
        pipeline, parts = build_pipeline(
            responses=[ok_response()],
            channels=self._channels(tmp_path, light_context=False),
            default_workdir=default,
            light_workdir=light,
        )
        pipeline.handle(make_ctx(user="U1"))
        assert parts["runner"].calls[0].workdir == default.resolve()

    def test_light_turn_does_not_attach_domain_knowledge(self, tmp_path: Path) -> None:
        """A light turn drops company domain knowledge. The owner gets domain knowledge
        in the same channel, so both run in one test.
        """
        light = tmp_path / "light"
        comp = FakeComposer()
        pipeline, _ = build_pipeline(
            responses=[ok_response(), ok_response()],
            # A repo workdir outside home is the condition for owner domain knowledge. The
            # test home is isolated under tmp_path, so an absolute path outside it is used.
            channels=self._channels(tmp_path, workdir=Path("/srv/repo")),
            default_workdir=tmp_path / "work",
            light_workdir=light,
            composer=comp,
        )
        pipeline.handle(make_ctx(user="UOWNER"))
        pipeline.handle(make_ctx(user="U1", ts="1700000002.000200",
                                 thread_ts="1700000002.000200"))
        assert comp.contexts[0].include_domain is True
        assert comp.contexts[1].include_domain is False


def test_knowledge_alias_also_goes_into_prompt_assembly():
    """If only the archive matches, writing the alias has no effect on knowledge
    selection.
    """
    composer = FakeComposer()
    pipeline, _ = build_pipeline(
        responses=[ok_response()],
        channels={"C1": ChannelConfig(channel_id="C1", name="개발-비공개", knowledge="개발")},
        composer=composer,
    )

    pipeline.handle(make_ctx())

    assert composer.contexts[0].channel_slug == "개발"


def test_dm_goes_to_prompt_assembly_with_same_slug():
    """If only the archive matches and knowledge selection diverges, the answer is
    not that channel's.
    """
    composer = FakeComposer()
    pipeline, _ = build_pipeline(responses=[ok_response()], composer=composer)

    pipeline.handle(make_ctx(channel="D0AAA"))

    assert composer.contexts[0].channel_slug == "dm"


class _knowledge_loading_assembler(FakeComposer):
    def compose_with_report(self, ctx: Any) -> tuple[str, Any]:
        from dataclasses import replace as _replace

        text, report = super().compose_with_report(ctx)
        return text, _replace(report, knowledge_text="status 4 = 배송완료")


class TestReviewKnowledgeLoadedIntoRequest:
    """The Stop hook review reads the knowledge carried in this turn's instructions."""

    def test_the_knowledge_body_produced_by_the_assembler_is_carried_in_the_request(self, tmp_path: Path) -> None:
        pipeline, parts = build_pipeline(
            responses=[ok_response()], tmp_path=tmp_path, composer=_knowledge_loading_assembler(),
        )
        pipeline.handle(make_ctx())
        runner: Any = parts["runner"]
        assert runner.calls[0].review_knowledge == "status 4 = 배송완료"

    def test_an_assembler_without_a_knowledge_body_gives_a_blank_value(self, tmp_path: Path) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx())
        runner: Any = parts["runner"]
        assert runner.calls[0].review_knowledge == ""


class TestWatchGuidanceReceivesActualResultLocation:
    """Linking the path in the notice to the path the reader reads is the pipeline's
    job. A test that substitutes it by hand passes even when that link breaks.
    """

    def test_the_assembly_context_receives_the_readers_slot_as_is(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1"))

        composed_ctx = deps["composer"].contexts[0]
        assert composed_ctx.watch_out_dir == str(deps["watch_results"].result_dir)


class TestCurrentUtteranceSpeakerPassedToPrompt:
    """With an empty transcript there was no speaker marker at all, and sentences
    with an omitted subject were read with speaker and addressee swapped.
    """

    def test_it_sends_with_the_sender_and_clock_time(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1", text="질문받는다."))

        current = deps["transcript"].current
        assert current.user == "U1"
        assert current.ts
        assert current.raw_text == "질문받는다."

    def test_even_with_an_empty_transcript_the_prompt_starts_with_the_speaker_header(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx(user="U1", text="질문받는다."))

        assert deps["runner"].calls[0].prompt.startswith("[")


class TestThisTurnBodyKeepsOriginalMention:
    """The current message body keeps Slack's raw <@ID> like transcript lines do; who
    was addressed is told by the `-> name` head. A readable name in the body gets
    copied into the answer, making a mention with no link and no notification.
    """

    def _prompt(self, deps: dict[str, Any]) -> str:
        return deps["runner"].calls[0].prompt

    def test_human_mention_goes_out_as_original_text(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response()],
            name_resolver=lambda user_id: {"U9": "홍길동"}.get(user_id, ""),
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="U1", text="<@U9> 확인해줘"))

        assert self._prompt(deps).strip().splitlines()[-1] == "<@U9> 확인해줘"

    def test_keeps_the_original_text_when_it_cannot_be_resolved(self, tmp_path: Path) -> None:
        pipeline, deps = build_pipeline(
            responses=[ok_response()], name_resolver=lambda user_id: "", tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(user="U1", text="<@U9> 확인해줘"))

        # The first line is the speaker head; what is checked is the body line.
        assert self._prompt(deps).strip().splitlines()[-1] == "<@U9> 확인해줘"

    def test_original_text_seen_by_recipient_verdict_is_unchanged(self, tmp_path: Path) -> None:
        """Slack's addressee policy reads the raw text. Substituting before that breaks
        the decision and the bot takes over words said to someone else.
        """
        ctx = make_ctx(user="U1", text="<@U9> 확인해줘")
        pipeline, _ = build_pipeline(
            responses=[ok_response()],
            name_resolver=lambda user_id: "홍길동",
            tmp_path=tmp_path,
        )
        pipeline.handle(ctx)

        assert ctx.text == "<@U9> 확인해줘"
        assert addresses_someone_else(ctx.text) is True


class _HeaderComposer(FakeComposer):
    """Composer with request_header, the same entry point as the real
    SystemPromptComposer.
    """

    def request_header(self, ctx: Any) -> str:
        return f"[머리] ch={ctx.channel} ts={ctx.thread_ts} run={ctx.watch_run_id}"


class TestRequestValueHeaderBlock:
    """Values that change per request go at the head of the user prompt.

    claude --resume ignores --append-system-prompt, so values left in the system
    prompt keep the first turn's content on following turns.
    """

    def test_new_value_is_prefixed_on_both_first_and_following_turns(self, tmp_path: Path) -> None:
        run_ids = iter(["run-1", "run-2"])
        pipeline, deps = build_pipeline(
            responses=[ok_response(), ok_response()], tmp_path=tmp_path,
            composer=_HeaderComposer(), new_run_id=lambda: next(run_ids),
        )
        pipeline.handle(make_ctx())
        pipeline.handle(make_ctx(ts="1700000002.000200"))

        calls = deps["runner"].calls
        assert calls[0].resume is False
        assert calls[1].resume is True
        assert calls[0].prompt.startswith(
            "[머리] ch=C1 ts=1700000001.000100 run=run-1\n\n"
        )
        assert calls[1].prompt.startswith(
            "[머리] ch=C1 ts=1700000001.000100 run=run-2\n\n"
        )
        assert all(c.request_header for c in deps["composer"].contexts)

    def test_new_session_retry_attaches_with_new_execution_id_too(self, tmp_path: Path) -> None:
        run_ids = iter(["run-1", "run-2"])
        pipeline, deps = build_pipeline(
            responses=[fail_response("nonzero_exit"), ok_response()], tmp_path=tmp_path,
            composer=_HeaderComposer(), new_run_id=lambda: next(run_ids),
        )
        pipeline.handle(make_ctx())

        calls = deps["runner"].calls
        assert calls[1].resume is False
        assert calls[1].prompt.startswith("[머리] ch=C1 ts=1700000001.000100 run=run-2\n\n")
        assert "run=run-1" not in calls[1].prompt

    def test_an_assembler_that_cannot_make_a_head_puts_it_in_the_system_prompt_as_before(
        self, tmp_path: Path,
    ) -> None:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline.handle(make_ctx())

        assert not deps["runner"].calls[0].prompt.startswith("[머리]")
        assert deps["composer"].contexts[0].request_header is False


def test_owner_turn_bundles_review_block_into_one() -> None:
    from slack_cli_agent.core.pipeline_env import EngineEnv
    from slack_cli_agent.guard.finish_review import VERIFY_MAX_BLOCKS_ENV

    env = EngineEnv.__new__(EngineEnv)._verify_cap_env
    assert env( "owner_trusted") == {VERIFY_MAX_BLOCKS_ENV: "1"}
    assert env("owner") == {VERIFY_MAX_BLOCKS_ENV: "1"}
    assert env("read") == {} and env("delegated") == {}
