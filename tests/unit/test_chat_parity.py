from __future__ import annotations

from pathlib import Path

from slack_cli_agent.auth.principal import Principal, TrustLevel, TurnTier
from slack_cli_agent.prompt.knowledge import KNOWLEDGE_FIXED, KNOWLEDGE_SELECTED, KnowledgeLoader
from slack_cli_agent.prompt.library import PromptLibrary
from slack_cli_agent.prompt.sections import (
    AskerSection,
    AskSection,
    CompositionContext,
    KnowledgeSection,
    SilenceRuleSection,
    TurnTierSection,
    WorkStyleSection,
)

_PRINCIPAL = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)


def _ctx(**overrides: object) -> CompositionContext:
    base: dict[str, object] = {
        "principal": _PRINCIPAL,
        "library": PromptLibrary(Path("/does/not/exist")),
    }
    base.update(overrides)
    return CompositionContext(**base)  # type: ignore[arg-type]


def _loader(tmp_path: Path) -> KnowledgeLoader:
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    (knowledge / "_common.md").write_text(
        "공통 규칙\n- 지난 정정 <!-- learn:2026-11-01 -->\n", encoding="utf-8",
    )
    (knowledge / "_metabase.md").write_text(
        "<!-- when: 메타베이스 -->\n메타베이스 권한 조회 지식", encoding="utf-8",
    )
    (knowledge / "잡담.md").write_text("채널 지식", encoding="utf-8")
    return KnowledgeLoader(tmp_path / "PERSONA.md", knowledge, always_skills=["metabase"])


class TestLearningLine:

    def test_chat_channel_loads_learning_line(self, tmp_path: Path) -> None:
        text, _ = _loader(tmp_path).knowledge_selection("잡담", "점심 추천", chat=True)
        assert "지난 정정 <!-- learn:2026-11-01 -->" in text
        assert "학습 기록" not in text

    def test_work_channel_drops_learning_line(self, tmp_path: Path) -> None:
        text, _ = _loader(tmp_path).knowledge_selection("잡담", "점심 추천")
        assert "<!-- learn:" not in text
        assert "학습 기록은 지침에서 뺐다" in text

    def test_section_passes_channel_mode(self, tmp_path: Path) -> None:
        loader = _loader(tmp_path)
        for ctx in (
            _ctx(knowledge=loader, channel_slug="잡담", channel_mode="chat"),
            _ctx(knowledge=loader, channel_slug="잡담", chat_level="active"),
        ):
            assert "<!-- learn:" in KnowledgeSection(part="fixed").render(ctx)
        work = _ctx(knowledge=loader, channel_slug="잡담", channel_mode="private")
        assert "<!-- learn:" not in KnowledgeSection(part="fixed").render(work)


class TestAlwaysLoadedSkillKnowledge:

    def test_chat_channel_does_not_load_if_word_does_not_match(self, tmp_path: Path) -> None:
        loader = _loader(tmp_path)
        fixed, _ = loader.knowledge_selection("잡담", "점심 추천", part=KNOWLEDGE_FIXED, chat=True)
        picked, _ = loader.knowledge_selection(
            "잡담", "점심 추천", part=KNOWLEDGE_SELECTED, chat=True,
        )
        assert "메타베이스 권한 조회 지식" not in fixed + picked
        assert "metabase :" in picked

    def test_chat_channel_also_loads_if_word_matches(self, tmp_path: Path) -> None:
        text, _ = _loader(tmp_path).knowledge_selection("잡담", "메타베이스 권한", chat=True)
        assert "메타베이스 권한 조회 지식" in text

    def test_work_channel_always_loads(self, tmp_path: Path) -> None:
        fixed, _ = _loader(tmp_path).knowledge_selection(
            "잡담", "점심 추천", part=KNOWLEDGE_FIXED,
        )
        assert "메타베이스 권한 조회 지식" in fixed


class TestUnaddressedWordsCriterion:

    def _render(self, level: str) -> str:
        return SilenceRuleSection().render(_ctx(unaddressed=True, chat_level=level))

    def test_normal_channel_is_received_lightly(self) -> None:
        text = self._render("normal")
        assert "너에 대해 하는 말. 이름을 부르거나 네가 한 일을 두고 하는 말" in text
        assert "한두 마디로 가볍게 받는다. 길게 늘이지 않는다." in text
        assert "정보 요청이나 실행을 기대하는 말에만 응답한다" not in text

    def test_pins_the_response_target_to_a_single_trigger_utterance(self) -> None:
        text = self._render("normal")
        assert "답할 대상은 지금 답할 말 하나다. 그 뒤에 달린 말은 맥락 참고용이다." in text
        assert "그 설명이 그대로 게시된다." in text

    def test_an_active_channel_also_gets_jokes(self) -> None:
        assert "가벼운 농담과 감상. 받아주면 자리가 부드러워진다" in self._render("active")

    def test_a_quiet_channel_gets_only_the_business(self) -> None:
        assert "너를 두고 한 말이라도 용건이 없으면 넘긴다" in self._render("quiet")


class TestBusinessBlock:

    def test_work_method_and_ask_guidance_dropped_from_chat_channel(self) -> None:
        chat = _ctx(channel_mode="chat")
        active = _ctx(chat_level="active", channel_mode="private")
        work = _ctx(channel_mode="private")
        for section in (WorkStyleSection(), AskSection()):
            assert section.applies_to(chat) is False
            assert section.applies_to(active) is False
            assert section.applies_to(work) is True

    def test_keeps_permission_notice_and_drops_only_lookup_inducement(self) -> None:
        chat = _ctx(channel_mode="chat", turn_tier=TurnTier.READ, turn_reads_only=True)
        text = TurnTierSection().render(chat)
        assert "권한 밖인 수단은 '이 턴 권한 밖'이라고 답한다" in text
        assert "조회 도구로 먼저 찾아 답한다" not in text

    def test_work_channel_keeps_lookup_inducement(self) -> None:
        work = _ctx(channel_mode="private", turn_tier=TurnTier.READ, turn_reads_only=True)
        assert "조회 도구로 먼저 찾아 답한다" in TurnTierSection().render(work)


class TestNameAfterMention:
    def test_one_line_goes_into_the_speaker_guidance(self) -> None:
        text = AskerSection().render(_ctx(asker_name="신영철", asker_id="UHG"))
        assert "<@사용자ID> 멘션 뒤에 같은 사람 이름을 또 쓰지 않는다." in text

    def test_also_enters_owner_turn(self) -> None:
        owner = Principal(user_id="U0", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
        text = AskerSection().render(_ctx(principal=owner))
        assert "<@사용자ID> 멘션 뒤에 같은 사람 이름을 또 쓰지 않는다." in text
