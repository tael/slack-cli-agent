"""Prompt assembly: PromptLibrary, KnowledgeLoader, SystemPromptComposer."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.core.errors import MissingPromptError
from slack_cli_agent.prompt.composer import SystemPromptComposer
from slack_cli_agent.prompt.knowledge import KnowledgeLoader
from slack_cli_agent.prompt.library import PromptLibrary
from slack_cli_agent.prompt.sections import (
    AskerSection,
    AuthoritySection,
    ChannelModeSection,
    CompositionContext,
    KnowledgeSection,
    OwnerNoteSection,
    PersonaSection,
    ReviewFormatSection,
    SensitiveGuardSection,
    SilenceRuleSection,
    SlackFormatSection,
    TrustedSection,
    WatchBackgroundSection,
    WatchSection,
)

OWNER = Principal(user_id="U_OWNER", channel="D1", trust=TrustLevel.OWNER, is_direct_message=True)
OWNER_PUBLIC = Principal(
    user_id="U_OWNER", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False
)
STRANGER = Principal(
    user_id="U_X", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False
)
TRUSTED = Principal(
    user_id="U_T", channel="C1", trust=TrustLevel.TRUSTED, is_direct_message=False
)

MODE_PROMPTS = {"private": "PROMPT_PRIVATE"}


def write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def prompts_dir(tmp_path: Path) -> Path:
    d = tmp_path / "prompts"
    d.mkdir()
    for name, body in {
        "prompt_private": "채널 프롬프트 <<NEVER_DISCLOSE>> <<SLACK_FORMAT>>",
        "prompt_default": "기본 채널 프롬프트",
        "owner_note": "소유자 안내",
        "non_owner_note": "비소유자 안내",
        "slack_format_rich": "리치 서식",
        "slack_format_plain": "평문 서식",
        "postmortem_note": "부검 안내",
        "debug_trace_note": "디버그 추적 안내",
        "format_review_note": "서식 점검 안내",
        "direction_note": "\n방향 안내",
        "trusted_note": "신뢰 안내",
        "sensitive_guard": "민감정보 가드",
        "full_authority_note": "최고권한 안내",
        "mechanism_note": "구조공개 안내",
        "watch_note": "지켜보기 안내",
        "watch_check_note": "확인만 하는 안내",
        "watch_background_note": "결과 파일 <<WATCH_RUN_ID>> 안내",
        "chat_guide_normal": "보통 채널 안내",
    }.items():
        write(d / f"{name}.md", body)
    return d


@pytest.fixture
def library(prompts_dir: Path) -> PromptLibrary:
    return PromptLibrary(prompts_dir, placeholders={"NEVER_DISCLOSE": "[절대금지]"})


@pytest.fixture
def knowledge(tmp_path: Path) -> KnowledgeLoader:
    persona_dir = tmp_path / "persona"
    persona_dir.mkdir()
    knowledge_dir = persona_dir / "knowledge"
    knowledge_dir.mkdir()
    persona_file = persona_dir / "PERSONA.md"
    write(persona_file, "페르소나 본문")
    return KnowledgeLoader(persona_file, knowledge_dir)


def base_sections() -> list:
    return [
        PersonaSection(),
        KnowledgeSection(),
        ChannelModeSection(MODE_PROMPTS, default_prompt="PROMPT_DEFAULT"),
        OwnerNoteSection(),
        SlackFormatSection(),
        ReviewFormatSection(),
        AskerSection(),
        TrustedSection(),
        SensitiveGuardSection(),
        AuthoritySection(),
        WatchSection(),
        WatchBackgroundSection(),
        SilenceRuleSection(),
    ]


class TestPromptLibrary:
    def test_missing_file_gives_missingprompterror(self, library: PromptLibrary) -> None:
        with pytest.raises(MissingPromptError):
            library.text("NOT_EXIST")

    def test_blank_file_gives_missingprompterror(self, prompts_dir: Path) -> None:
        write(prompts_dir / "empty.md", "   \n  ")
        library = PromptLibrary(prompts_dir)
        with pytest.raises(MissingPromptError):
            library.text("EMPTY")

    def test_fills_slot_table(self, library: PromptLibrary) -> None:
        text = library.text("PROMPT_PRIVATE")
        assert text == "채널 프롬프트 [절대금지] <<SLACK_FORMAT>>"

    def test_slot_in_keep_slots_is_not_substituted(self, library: PromptLibrary) -> None:
        text = library.text("PROMPT_PRIVATE", keep_slots=("NEVER_DISCLOSE",))
        assert text == "채널 프롬프트 <<NEVER_DISCLOSE>> <<SLACK_FORMAT>>"


class TestKnowledgeLoader:
    def test_empty_string_when_persona_file_is_missing(self, tmp_path: Path) -> None:
        loader = KnowledgeLoader(tmp_path / "없음.md", tmp_path / "knowledge")
        assert loader.persona_text() == ""

    def test_reads_persona_body(self, knowledge: KnowledgeLoader) -> None:
        assert knowledge.persona_text() == "페르소나 본문"

    def test_the_domain_file_is_attached_only_when_include_domain(self, tmp_path: Path) -> None:
        persona_file = tmp_path / "PERSONA.md"
        write(persona_file, "페르소나")
        domain_file = tmp_path / "DOMAIN.md"
        write(domain_file, "도메인 사실")
        loader = KnowledgeLoader(persona_file, tmp_path / "knowledge", domain_file)
        assert loader.persona_text(include_domain=False) == "페르소나"
        assert loader.persona_text(include_domain=True) == "페르소나\n\n도메인 사실"

    def test_without_when_marker_it_is_always_loaded(self, knowledge: KnowledgeLoader, tmp_path: Path) -> None:
        write(tmp_path / "persona" / "knowledge" / "_어조.md", "늘 싣는 지식")
        text = knowledge.knowledge_text("chan", "아무 말")
        assert "늘 싣는 지식" in text

    def test_when_marker_is_loaded_only_if_its_word_is_in_the_body(
        self, knowledge: KnowledgeLoader, tmp_path: Path
    ) -> None:
        write(
            tmp_path / "persona" / "knowledge" / "_배포.md",
            "<!-- when: deploy,pipeline -->\n배포 지식",
        )
        assert "배포 지식" not in knowledge.knowledge_text("chan", "오늘 날씨")
        assert "배포 지식" in knowledge.knowledge_text("chan", "pipeline 상태 보여줘")

    def test_unloaded_files_leave_their_names(
        self, knowledge: KnowledgeLoader, tmp_path: Path
    ) -> None:
        write(
            tmp_path / "persona" / "knowledge" / "_배포.md",
            "<!-- when: deploy -->\n내용",
        )
        text = knowledge.knowledge_text("chan", "무관한 말")
        assert "배포" in text
        assert "지금 싣지 않은 주제별 지식" in text

    def test_per_channel_knowledge_is_attached_when_present(self, knowledge: KnowledgeLoader, tmp_path: Path) -> None:
        write(tmp_path / "persona" / "knowledge" / "chan.md", "이 채널만의 지식")
        text = knowledge.knowledge_text("chan", "")
        assert "이 채널만의 지식" in text
        assert "이 채널의 지식" in text


class TestSystemPromptComposer:
    def _compose(self, library, knowledge, principal, **kwargs) -> str:
        composer = SystemPromptComposer(library, knowledge, base_sections())
        ctx = CompositionContext(principal=principal, channel_mode="private", **kwargs)
        return composer.compose(ctx)

    def test_general_user_keeps_never_disclose_substituted(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        text = self._compose(library, knowledge, STRANGER)
        assert "[절대금지]" in text
        assert "<<NEVER_DISCLOSE>>" not in text

    def test_never_disclose_is_removed_in_top_permission_slot(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        text = self._compose(library, knowledge, OWNER)
        assert "[절대금지]" not in text
        assert "<<NEVER_DISCLOSE>>" not in text
        assert "최고권한 안내" in text

    def test_sensitive_info_guard_is_attached_unless_top_permission(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        text = self._compose(library, knowledge, STRANGER)
        assert "민감정보 가드" in text

    def test_no_sensitive_info_guard_attached_to_owner(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        text = self._compose(library, knowledge, OWNER_PUBLIC)
        assert "민감정보 가드" not in text

    def test_trusted_user_gets_trust_guidance(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        text = self._compose(library, knowledge, TRUSTED)
        assert "신뢰 안내" in text

    def test_general_user_gets_no_trust_guidance(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        text = self._compose(library, knowledge, STRANGER)
        assert "신뢰 안내" not in text

    def test_a_rich_channel_gets_rich_formatting(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        text = self._compose(library, knowledge, STRANGER, is_rich=True)
        assert "리치 서식" in text
        assert "평문 서식" not in text

    def test_plain_channel_gets_plain_formatting(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        text = self._compose(library, knowledge, STRANGER, is_rich=False)
        assert "평문 서식" in text

    def test_postmortem_slot_gets_no_watch_guidance(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        text = self._compose(library, knowledge, STRANGER, postmortem=True)
        assert "부검 안내" in text
        assert "지켜보기 안내" not in text

    def test_regular_conversation_gets_watch_guidance_attached(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        text = self._compose(library, knowledge, STRANGER)
        assert "지켜보기 안내" in text

    def test_silence_rule_attached_if_not_called(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        text = self._compose(library, knowledge, STRANGER, unaddressed=True)
        assert "[침묵]" in text
        assert "보통 채널 안내" in text

    def test_the_assembly_order_equals_the_source(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        """persona -> channel knowledge -> channel mode -> speaker -> trust -> root -> watch."""
        text = self._compose(library, knowledge, OWNER, asker_name="누군가")
        assert (
            text.index("페르소나 본문")
            < text.index("채널 프롬프트")
            < text.index("최고권한 안내")
            < text.index("지켜보기 안내")
        )


class TestPresentPeopleSection:
    """Notice about who else is present.

    With one other speaker there is nobody to talk about as if absent, so it is only written
    once three or more people are in the thread.
    """

    def test_not_attached_if_fewer_than_two_humans(self) -> None:
        from slack_cli_agent.prompt.sections import CompositionContext, PresentPeopleSection

        section = PresentPeopleSection()
        ctx = CompositionContext(principal=STRANGER, people=(("홍길동", "<@U1>"),))
        assert section.applies_to(ctx) is False

    def test_attached_if_two_or_more_humans(self) -> None:
        from slack_cli_agent.prompt.sections import CompositionContext, PresentPeopleSection

        section = PresentPeopleSection()
        ctx = CompositionContext(
            principal=STRANGER,
            people=(("홍길동", "<@U1>"), ("임꺽정", "<@U2>")),
        )
        assert section.applies_to(ctx) is True
        text = section.render(ctx)
        assert "이 대화에 참여한 사람 목록이다" in text
        assert "- 홍길동 <@U1>" in text
        assert "- 임꺽정 <@U2>" in text
        assert "그 사람을 없는 사람처럼 말하지 않는다." in text

    def test_the_person_who_spoke_to_it_gets_the_display_mark(self) -> None:
        from slack_cli_agent.prompt.sections import CompositionContext, PresentPeopleSection

        section = PresentPeopleSection()
        ctx = CompositionContext(
            principal=STRANGER,
            asker_id="U1",
            people=(("홍길동", "<@U1>"), ("임꺽정", "<@U2>")),
        )
        text = section.render(ctx)
        assert "- 홍길동 <@U1>  (지금 말을 건 사람)" in text
        assert "- 임꺽정 <@U2>  (지금 말을 건 사람)" not in text


class TestAttachmentSection:
    """Attachments were stored but their existence never reached the prompt."""

    def test_no_attachment_means_nothing_is_attached(self) -> None:
        from slack_cli_agent.prompt.sections import AttachmentSection, CompositionContext

        section = AttachmentSection()
        ctx = CompositionContext(principal=STRANGER)
        assert section.applies_to(ctx) is False

    def test_a_stored_attachment_is_announced_by_name_and_path(self) -> None:
        from slack_cli_agent.prompt.sections import AttachmentSection, CompositionContext

        section = AttachmentSection()
        ctx = CompositionContext(
            principal=STRANGER,
            files=({"name": "photo.png", "mimetype": "image/png", "local_path": "/tmp/a/photo.png"},),
        )
        assert section.applies_to(ctx) is True
        text = section.render(ctx)
        assert "이 말에 파일이 붙어 있다." in text
        assert "- photo.png (image/png) : /tmp/a/photo.png" in text
        assert "그 경로를 열어 내용을 직접 보고 답한다." in text
        assert "Read" not in text

    def test_reports_the_download_failure_count(self) -> None:
        from slack_cli_agent.prompt.sections import AttachmentSection, CompositionContext

        section = AttachmentSection()
        ctx = CompositionContext(principal=STRANGER, missed_files=2)
        assert section.applies_to(ctx) is True
        text = section.render(ctx)
        assert "내려받지 못한 파일이 2개 있다." in text
        assert "그 파일 내용은 모르는 채로 답한다는 것을 밝힌다." in text


class TestThreadRootAttachment:
    def test_thread_photo_is_announced_apart_from_own_files(self) -> None:
        from slack_cli_agent.prompt.sections import AttachmentSection, CompositionContext

        ctx = CompositionContext(
            principal=STRANGER,
            files=({"name": "s.jpg", "mimetype": "image/jpeg", "local_path": "/tmp/t/s.jpg", "from_thread": True},),
        )
        text = AttachmentSection().render(ctx)
        assert "이 말에 파일이 붙어 있다." not in text
        assert "이 스레드 첫 글에 붙어 있던 파일이다." in text
        assert "- s.jpg (image/jpeg) : /tmp/t/s.jpg" in text
        assert "열어 보기 전에 앞선 답이 틀렸다고 정정하지 않는다." in text


class TestPromptLibraryDefaultsFallback:
    """Falls back to the prompts packaged with the code when the state dir has none."""

    def test_uses_state_directory_one_if_present(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "state_prompts"
        state_dir.mkdir()
        defaults_dir = tmp_path / "pkg_defaults"
        defaults_dir.mkdir()
        write(state_dir / "owner_note.md", "상태 디렉터리 본문")
        write(defaults_dir / "owner_note.md", "패키지 기본 본문")
        library = PromptLibrary(state_dir, defaults_dir=defaults_dir)
        assert library.text("OWNER_NOTE") == "상태 디렉터리 본문"

    def test_uses_package_default_if_absent_in_state_directory(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "state_prompts"
        state_dir.mkdir()
        defaults_dir = tmp_path / "pkg_defaults"
        defaults_dir.mkdir()
        write(defaults_dir / "owner_note.md", "패키지 기본 본문")
        library = PromptLibrary(state_dir, defaults_dir=defaults_dir)
        assert library.text("OWNER_NOTE") == "패키지 기본 본문"

    def test_if_neither_exists_missing_prompt_error(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "state_prompts"
        state_dir.mkdir()
        defaults_dir = tmp_path / "pkg_defaults"
        defaults_dir.mkdir()
        library = PromptLibrary(state_dir, defaults_dir=defaults_dir)
        with pytest.raises(MissingPromptError):
            library.text("OWNER_NOTE")

    def test_omitted_defaults_dir_uses_package_bundled_assets(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "state_prompts"
        state_dir.mkdir()
        library = PromptLibrary(state_dir)
        from slack_cli_agent.prompt.sections import DEFAULT_PROMPT, mode_prompt_names

        required = {DEFAULT_PROMPT, *mode_prompt_names().values()}
        required |= {
            "OWNER_NOTE",
            "NON_OWNER_NOTE",
            "SLACK_FORMAT_RICH",
            "SLACK_FORMAT_PLAIN",
            "POSTMORTEM_NOTE",
            "DEBUG_TRACE_NOTE",
            "FORMAT_REVIEW_NOTE",
            "DIRECTION_NOTE",
            "TRUSTED_NOTE",
            "SENSITIVE_GUARD",
            "FULL_AUTHORITY_NOTE",
            "MECHANISM_NOTE",
            "WATCH_NOTE",
            "WATCH_CHECK_NOTE",
            "WATCH_BACKGROUND_NOTE",
            "CHAT_GUIDE_ACTIVE",
            "CHAT_GUIDE_NORMAL",
            "CHAT_GUIDE_QUIET",
        }
        for name in required:
            assert library.text(name).strip(), f"{name} 기본 프롬프트가 비어 있다"


class TestWatchCheckTurnGuidance:
    """A check turn must only read. The ordinary watch instructions explain how to register a
    new watch, which would nudge a check turn into starting new work.
    """

    def _assemble(self, library: PromptLibrary, knowledge: KnowledgeLoader, *, watch_check: bool) -> str:
        composer = SystemPromptComposer(library, knowledge, base_sections())
        return composer.compose(
            CompositionContext(principal=OWNER, watch_check=watch_check)
        )

    def test_general_turn_receives_registration_guidance(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        body = self._assemble(library, knowledge, watch_check=False)
        assert "지켜보기 안내" in body
        assert "확인만 하는 안내" not in body

    def test_confirm_turn_receives_only_confirmation_guidance(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        body = self._assemble(library, knowledge, watch_check=True)
        assert "확인만 하는 안내" in body
        assert "지켜보기 안내" not in body


class TestWatchResultFileGuidance:
    """If the model picks the result file name, two watches can collide and the code cannot know
    which file a check turn should read, so the name is issued by the code.
    """

    def _assemble(self, library: PromptLibrary, knowledge: KnowledgeLoader, **overrides: Any) -> str:
        composer = SystemPromptComposer(library, knowledge, base_sections())
        return composer.compose(CompositionContext(principal=OWNER, **overrides))

    def test_the_issued_name_goes_into_the_guidance(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        body = self._assemble(library, knowledge, watch_run_id="9f3a2b1c", watch_out_dir="/w")

        assert "결과 파일 9f3a2b1c 안내" in body

    def test_does_not_give_that_guidance_when_no_name(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        """An unsubstituted slot would be used by the model as the file name verbatim."""
        body = self._assemble(library, knowledge)

        assert "결과 파일" not in body
        assert "WATCH_RUN_ID" not in body

    def test_not_given_on_a_confirm_turn(
        self, library: PromptLibrary, knowledge: KnowledgeLoader
    ) -> None:
        """A check turn must not start new background work."""
        body = self._assemble(
            library, knowledge, watch_check=True, watch_run_id="9f3a2b1c", watch_out_dir="/w",
        )

        assert "결과 파일" not in body


class TestResultAssembledFromBundledAssets:
    """A reduced fixture would miss a misspelled slot or a moved asset path, so this checks the
    real packaged assets land in the final prompt.
    """

    def test_result_file_path_goes_in_as_is(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "prompts"
        state_dir.mkdir()
        composer = SystemPromptComposer(
            PromptLibrary(state_dir),
            KnowledgeLoader(tmp_path / "없음.md", tmp_path / "knowledge"),
            base_sections(),
        )

        body = composer.compose(
            CompositionContext(
                principal=OWNER, watch_run_id="fixed-run-id", watch_out_dir="/상태/watch-out",
            )
        )

        assert "/상태/watch-out/fixed-run-id.out" in body
        assert "<<WATCH_RUN_ID>>" not in body


class TestLearningKnowledgeLoadedAlong:
    """Human-written and learned knowledge live in separate directories.

    Splitting them and then loading only one side makes everything learned vanish from the prompt.
    """

    @pytest.fixture(autouse=True)
    def _directory(self, tmp_path: Path) -> None:
        for name in ("knowledge", "learned"):
            (tmp_path / name).mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _loader(tmp_path: Path) -> KnowledgeLoader:
        return KnowledgeLoader(
            tmp_path / "없음.md",
            tmp_path / "knowledge",
            learned_dir=tmp_path / "learned",
        )

    def test_also_loads_the_common_file_learning_accumulated(self, tmp_path: Path) -> None:
        write(tmp_path / "learned" / "_writing-style.md", "학습이 쌓은 문체")
        assert "학습이 쌓은 문체" in self._loader(tmp_path).knowledge_text("")

    def test_also_loads_the_channel_file_learning_accumulated(self, tmp_path: Path) -> None:
        write(tmp_path / "learned" / "잡담.md", "학습이 쌓은 채널 사실")
        assert "학습이 쌓은 채널 사실" in self._loader(tmp_path).knowledge_text("잡담")

    def test_includes_both_sources_even_if_name_same(self, tmp_path: Path) -> None:
        """With the files split, the same name on both sides is normal."""
        write(tmp_path / "knowledge" / "잡담.md", "사람이 쓴 것")
        write(tmp_path / "learned" / "잡담.md", "학습이 쌓은 것")
        text = self._loader(tmp_path).knowledge_text("잡담")
        assert "사람이 쓴 것" in text
        assert "학습이 쌓은 것" in text

    def test_states_that_it_was_accumulated_by_learning(self, tmp_path: Path) -> None:
        """Unlabelled, it reads with the same weight as what a human confirmed."""
        write(tmp_path / "learned" / "잡담.md", "학습이 쌓은 것")
        text = self._loader(tmp_path).knowledge_text("잡담")
        assert "학습" in text.split("학습이 쌓은 것")[0]

    def test_words_written_by_human_come_first(self, tmp_path: Path) -> None:
        write(tmp_path / "knowledge" / "잡담.md", "사람이 쓴 것")
        write(tmp_path / "learned" / "잡담.md", "학습이 쌓은 것")
        text = self._loader(tmp_path).knowledge_text("잡담")
        assert text.index("사람이 쓴 것") < text.index("학습이 쌓은 것")

    def test_behaves_as_before_when_no_learning_directory_is_given(self, tmp_path: Path) -> None:
        write(tmp_path / "knowledge" / "잡담.md", "사람이 쓴 것")
        loader = KnowledgeLoader(tmp_path / "없음.md", tmp_path / "knowledge")
        assert "사람이 쓴 것" in loader.knowledge_text("잡담")

    def test_learning_common_file_also_follows_the_when_notation(self, tmp_path: Path) -> None:
        """Loading it by a different rule makes the same notation behave differently per place."""
        write(tmp_path / "learned" / "_배포.md", "<!-- when: 배포 -->\n배포 지식")
        loader = self._loader(tmp_path)
        assert "배포 지식" not in loader.knowledge_text("", prompt="잡담 얘기")
        assert "배포 지식" in loader.knowledge_text("", prompt="배포 얘기")


class TestBotOnlyLocalRulesLoadedLast:
    """knowledge/ is overwritten daily from the sibling bot, so rules meant for one bot only live
    in local/, outside the mirror, and are appended last to override every other knowledge source.
    """

    @pytest.fixture(autouse=True)
    def _directory(self, tmp_path: Path) -> None:
        for name in ("knowledge", "learned", "local"):
            (tmp_path / name).mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _loader(tmp_path: Path) -> KnowledgeLoader:
        return KnowledgeLoader(
            tmp_path / "없음.md",
            tmp_path / "knowledge",
            learned_dir=tmp_path / "learned",
            local_dir=tmp_path / "local",
        )

    def test_the_local_channel_rules_are_loaded(self, tmp_path: Path) -> None:
        write(tmp_path / "local" / "잡담.md", "이 봇만의 규정")
        assert "이 봇만의 규정" in self._loader(tmp_path).knowledge_text("잡담")

    def test_states_bot_only_rule(self, tmp_path: Path) -> None:
        write(tmp_path / "local" / "잡담.md", "이 봇만의 규정")
        text = self._loader(tmp_path).knowledge_text("잡담")
        assert "이 봇만의 채널 규정" in text.split("이 봇만의 규정")[0]

    def test_the_local_rules_come_last(self, tmp_path: Path) -> None:
        write(tmp_path / "knowledge" / "잡담.md", "사람이 쓴 것")
        write(tmp_path / "learned" / "잡담.md", "학습이 쌓은 것")
        write(tmp_path / "local" / "잡담.md", "이 봇만의 규정")
        text = self._loader(tmp_path).knowledge_text("잡담")
        assert text.index("사람이 쓴 것") < text.index("이 봇만의 규정")
        assert text.index("학습이 쌓은 것") < text.index("이 봇만의 규정")

    def test_local_loads_only_the_channel_file_and_ignores_the_common_one(self, tmp_path: Path) -> None:
        """local/ holds per-channel rules only; shared knowledge stays in the mirrored knowledge/."""
        write(tmp_path / "local" / "_공통.md", "로컬 공통")
        assert "로컬 공통" not in self._loader(tmp_path).knowledge_text("잡담")

    def test_without_a_local_directory_it_behaves_as_before(self, tmp_path: Path) -> None:
        write(tmp_path / "knowledge" / "잡담.md", "사람이 쓴 것")
        loader = KnowledgeLoader(tmp_path / "없음.md", tmp_path / "knowledge")
        assert "사람이 쓴 것" in loader.knowledge_text("잡담")

    def test_a_missing_local_file_is_skipped(self, tmp_path: Path) -> None:
        write(tmp_path / "knowledge" / "잡담.md", "사람이 쓴 것")
        text = self._loader(tmp_path).knowledge_text("잡담")
        assert "사람이 쓴 것" in text
        assert "이 봇만의 채널 규정" not in text

    def test_no_channel_slug_means_local_is_not_loaded(self, tmp_path: Path) -> None:
        write(tmp_path / "local" / "잡담.md", "이 봇만의 규정")
        assert "이 봇만의 규정" not in self._loader(tmp_path).knowledge_text("")


class TestReadingDuringMigration:
    """A channel knowledge file can vanish between `exists()` and the read while a rename runs."""

    def test_skips_channel_file_that_vanished_while_reading(self, tmp_path, monkeypatch) -> None:
        knowledge_dir = tmp_path / "knowledge"
        knowledge_dir.mkdir()
        (knowledge_dir / "_공통.md").write_text("공통 지식", encoding="utf-8")
        (knowledge_dir / "잡담.md").write_text("채널 지식", encoding="utf-8")
        loader = KnowledgeLoader(tmp_path / "없음.md", knowledge_dir)

        original = Path.read_text

        def vanishes(self, *args, **kwargs):
            if self.name == "잡담.md":
                raise FileNotFoundError(2, "No such file or directory", str(self))
            return original(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", vanishes)

        assert "공통 지식" in loader.knowledge_text("잡담")
