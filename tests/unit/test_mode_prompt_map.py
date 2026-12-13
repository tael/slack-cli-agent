"""Channel mode to prompt file mapping, and skill files that load regardless of trigger words."""

from __future__ import annotations

from pathlib import Path

import pytest

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.core.application import ALWAYS_SKILLS
from slack_cli_agent.prompt.knowledge import KnowledgeLoader
from slack_cli_agent.prompt.library import PromptLibrary
from slack_cli_agent.prompt.sections import (
    DEFAULT_PROMPT,
    KNOWN_MODES,
    ChannelModeSection,
    CompositionContext,
    mode_prompt_names,
)

PRINCIPAL = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestKNOWN_MODES:
    def test_chat_mode_included(self) -> None:
        assert "chat" in KNOWN_MODES

    def test_existing_mode_also_stays(self) -> None:
        assert {"private", "agent_coach", "api_helpdesk"} <= set(KNOWN_MODES)

    def test_each_mode_maps_to_a_prompt_name(self) -> None:
        names = mode_prompt_names()
        assert names["chat"] == "PROMPT_CHAT"
        assert names["private"] == "PROMPT_PRIVATE"
        assert names["agent_coach"] == "PROMPT_AGENT_COACH"
        assert names["api_helpdesk"] == "PROMPT_API_HELPDESK"


class TestPackageDefaultPrompt:
    """Mapped names must exist as packaged assets, so an empty state dir raises no MissingPromptError."""

    def test_every_mode_has_a_default_asset(self, tmp_path: Path) -> None:
        empty_state = tmp_path / "state_prompts"
        empty_state.mkdir()
        library = PromptLibrary(empty_state)
        for mode, prompt_name in mode_prompt_names().items():
            text = library.text(prompt_name)
            assert text.strip(), f"{mode} -> {prompt_name} 본문이 비어 있다"

    def test_default_prompt_also_exists(self, tmp_path: Path) -> None:
        empty_state = tmp_path / "state_prompts"
        empty_state.mkdir()
        library = PromptLibrary(empty_state)
        assert library.text(DEFAULT_PROMPT).strip()


class TestChannelModeSectionMapping:
    @pytest.fixture
    def prompts_dir(self, tmp_path: Path) -> Path:
        d = tmp_path / "prompts"
        for name, body in {
            "prompt_private": "사적 채널 조각",
            "prompt_agent_coach": "코치 채널 조각",
            "prompt_api_helpdesk": "헬프데스크 채널 조각",
            "prompt_chat": "잡담 채널 조각",
            "prompt_default": "기본 채널 조각",
        }.items():
            write(d / f"{name}.md", body)
        return d

    @pytest.fixture
    def library(self, prompts_dir: Path) -> PromptLibrary:
        return PromptLibrary(prompts_dir)

    @pytest.mark.parametrize(
        ("mode", "expected"),
        [
            ("private", "사적 채널 조각"),
            ("agent_coach", "코치 채널 조각"),
            ("api_helpdesk", "헬프데스크 채널 조각"),
            ("chat", "잡담 채널 조각"),
        ],
    )
    def test_it_picks_the_expected_fragments_per_mode(
        self, library: PromptLibrary, mode: str, expected: str
    ) -> None:
        section = ChannelModeSection(mode_prompt_names(), default_prompt=DEFAULT_PROMPT)
        ctx = CompositionContext(principal=PRINCIPAL, channel_mode=mode, library=library)
        assert section.render(ctx) == expected

    def test_an_unknown_mode_falls_to_the_default_fragment(self, library: PromptLibrary) -> None:
        section = ChannelModeSection(mode_prompt_names(), default_prompt=DEFAULT_PROMPT)
        ctx = CompositionContext(principal=PRINCIPAL, channel_mode="없는모드", library=library)
        assert section.render(ctx) == "기본 채널 조각"


class TestAlwaysSkillsDefaults:
    def test_default_value_is_empty_tuple(self) -> None:
        """Org-specific skill names must not ship in the repo; only the shared skeleton does."""
        assert ALWAYS_SKILLS == ()


class TestKnowledgeLoaderAlwaysOnSkills:
    @pytest.fixture
    def persona_file(self, tmp_path: Path) -> Path:
        p = tmp_path / "persona" / "PERSONA.md"
        write(p, "페르소나")
        return p

    @pytest.fixture
    def knowledge_dir(self, tmp_path: Path) -> Path:
        d = tmp_path / "persona" / "knowledge"
        d.mkdir(parents=True)
        write(d / "_metabase.md", "<!-- when: metabase,메타베이스 -->\n메타베이스 스킬 지식")
        return d

    def test_non_matching_trigger_drops_default(
        self, persona_file: Path, knowledge_dir: Path
    ) -> None:
        loader = KnowledgeLoader(persona_file, knowledge_dir)
        text = loader.knowledge_text("chan", "오늘 날씨 어때")
        assert "메타베이스 스킬 지식" not in text

    def test_always_skills_member_loaded_regardless_of_trigger(
        self, persona_file: Path, knowledge_dir: Path
    ) -> None:
        loader = KnowledgeLoader(persona_file, knowledge_dir, always_skills=("metabase",))
        text = loader.knowledge_text("chan", "오늘 날씨 어때")
        assert "메타베이스 스킬 지식" in text

    def test_non_always_skills_member_still_follows_trigger(
        self, persona_file: Path, knowledge_dir: Path
    ) -> None:
        loader = KnowledgeLoader(persona_file, knowledge_dir, always_skills=("다른스킬",))
        text = loader.knowledge_text("chan", "오늘 날씨 어때")
        assert "메타베이스 스킬 지식" not in text

    def test_matching_trigger_is_loaded_regardless_of_always_skills(
        self, persona_file: Path, knowledge_dir: Path
    ) -> None:
        loader = KnowledgeLoader(persona_file, knowledge_dir)
        text = loader.knowledge_text("chan", "메타베이스 조회해줘")
        assert "메타베이스 스킬 지식" in text



class TestChannelModeSectionChitchatActive:
    """chat=active must beat mode: a channel left at mode=private was getting the formal prompt."""

    @pytest.fixture
    def library(self, tmp_path: Path) -> PromptLibrary:
        d = tmp_path / "prompts"
        write(d / "prompt_private.md", "사적 채널 조각")
        write(d / "prompt_chat.md", "잡담 채널 조각")
        write(d / "prompt_default.md", "기본 채널 조각")
        return PromptLibrary(d)

    def test_active_chatter_fragment_wins(self, library: PromptLibrary) -> None:
        section = ChannelModeSection(mode_prompt_names(), default_prompt=DEFAULT_PROMPT)
        ctx = CompositionContext(
            principal=PRINCIPAL, channel_mode="private", chat_level="active", library=library,
        )
        assert section.render(ctx) == "잡담 채널 조각"

    @pytest.mark.parametrize("level", ["normal", "quiet"])
    def test_non_active_follows_mode(self, library: PromptLibrary, level: str) -> None:
        section = ChannelModeSection(mode_prompt_names(), default_prompt=DEFAULT_PROMPT)
        ctx = CompositionContext(
            principal=PRINCIPAL, channel_mode="private", chat_level=level, library=library,
        )
        assert section.render(ctx) == "사적 채널 조각"
