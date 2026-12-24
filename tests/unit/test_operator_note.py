"""Operator speaker-note selection and the mechanism-disclosure channel wiring.

- Non-owners named by a channel's operators get execution tools, so NON_OWNER_NOTE
  (which says read-only) must not be used; OPERATOR_NOTE, or OPERATOR_FULL_NOTE on
  operator_full channels, is used instead. Review/debug/format-check turns lack
  execution tools and keep the read-only note.
- disclose_mechanism is decided by AccessPolicy.may_disclose_mechanism and must reach
  CompositionContext.mechanism_open so MECHANISM_NOTE is included on non-owner turns.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.prompt.composer import SystemPromptComposer
from slack_cli_agent.prompt.knowledge import KnowledgeLoader
from slack_cli_agent.prompt.library import PromptLibrary
from slack_cli_agent.prompt.sections import (
    AuthoritySection,
    ChannelModeSection,
    CompositionContext,
    OwnerNoteSection,
)


def _principal(trust: TrustLevel) -> Principal:
    return Principal(user_id="U1", channel="C1", trust=trust, is_direct_message=False)


def _library(tmp_path: Path) -> PromptLibrary:
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    for name, body in {
        "prompt_default": "채널 프롬프트 <<NEVER_DISCLOSE>>",
        "owner_note": "소유자 안내",
        "non_owner_note": "읽기 전용 안내",
        "operator_note": "operator 안내",
        "operator_full_note": "operator 전체 안내",
        "mechanism_note": "구조공개 안내",
        "full_authority_note": "최고권한 안내",
    }.items():
        (prompts / f"{name}.md").write_text(body, encoding="utf-8")
    return PromptLibrary(prompts, placeholders={"NEVER_DISCLOSE": "[절대금지]"})


def _compose(tmp_path: Path, trust: TrustLevel, **kwargs: Any) -> str:
    persona = tmp_path / "persona"
    persona.mkdir(exist_ok=True)
    (persona / "knowledge").mkdir(exist_ok=True)
    composer = SystemPromptComposer(
        _library(tmp_path),
        KnowledgeLoader(persona / "PERSONA.md", persona / "knowledge"),
        [ChannelModeSection({}, default_prompt="PROMPT_DEFAULT"), OwnerNoteSection(), AuthoritySection()],
    )
    return composer.compose(CompositionContext(principal=_principal(trust), **kwargs))


class TestSpeakerGuidelineBranch:
    def test_non_owner_operator_receives_the_operator_guideline(self, tmp_path: Path) -> None:
        text = _compose(tmp_path, TrustLevel.GENERAL, operator=True)
        assert "operator 안내" in text
        assert "읽기 전용 안내" not in text

    def test_operator_full_channel_receives_the_whole_guideline(self, tmp_path: Path) -> None:
        text = _compose(tmp_path, TrustLevel.TRUSTED, operator=True, operator_full=True)
        assert "operator 전체 안내" in text
        assert "읽기 전용 안내" not in text

    @pytest.mark.parametrize("aside", ["postmortem", "debug_trace", "format_review"])
    def test_aside_turn_keeps_read_only_guideline(self, tmp_path: Path, aside: str) -> None:
        text = _compose(tmp_path, TrustLevel.GENERAL, operator=True, **{aside: True})
        assert "읽기 전용 안내" in text
        assert "operator" not in text

    def test_non_owner_non_operator_gets_the_read_only_guideline(self, tmp_path: Path) -> None:
        text = _compose(tmp_path, TrustLevel.GENERAL, operator_full=True)
        assert "읽기 전용 안내" in text
        assert "operator" not in text

    def test_owner_gets_owner_guideline(self, tmp_path: Path) -> None:
        text = _compose(tmp_path, TrustLevel.OWNER, operator=True)
        assert "소유자 안내" in text
        assert "operator" not in text

    def test_structure_disclosure_channel_clears_guard_placeholder_and_loads_guidance(self, tmp_path: Path) -> None:
        text = _compose(tmp_path, TrustLevel.GENERAL, operator=True, mechanism_open=True)
        assert "구조공개 안내" in text
        assert "[절대금지]" not in text
        assert "<<NEVER_DISCLOSE>>" not in text


class TestBundledDefaultGuidelines:
    @pytest.mark.parametrize("name", ["OPERATOR_NOTE", "OPERATOR_FULL_NOTE"])
    def test_reads_bundled_copy_even_if_absent_in_state_directory(self, tmp_path: Path, name: str) -> None:
        empty = tmp_path / "state_prompts"
        empty.mkdir()
        assert PromptLibrary(empty).text(name).strip()


class TestPipelineConnection:
    def _ctx(self, tmp_path: Path, config: ChannelConfig, user: str, *, disclose: bool = False) -> Any:
        pipeline, deps = build_pipeline(
            responses=[ok_response()], channels={"C1": config}, tmp_path=tmp_path,
        )
        deps["access"].disclose_channels = {"C1"} if disclose else set()
        pipeline.handle(make_ctx(channel="C1", user=user))
        return deps["composer"].contexts[0]

    def test_structure_disclosure_verdict_is_carried_in_context(self, tmp_path: Path) -> None:
        config = ChannelConfig.from_dict("C1", {"disclose_mechanism": True})
        assert self._ctx(tmp_path, config, "U1", disclose=True).mechanism_open is True

    def test_off_unless_structure_disclosure(self, tmp_path: Path) -> None:
        config = ChannelConfig.from_dict("C1", {})
        assert self._ctx(tmp_path, config, "U1").mechanism_open is False

    def test_turns_on_for_the_operator_in_an_operator_full_channel(self, tmp_path: Path) -> None:
        config = ChannelConfig.from_dict("C1", {"operators": ["U1"], "operator_full": True})
        ctx = self._ctx(tmp_path, config, "U1")
        assert ctx.operator is True
        assert ctx.operator_full is True

    def test_non_operator_also_turns_operator_full_off(self, tmp_path: Path) -> None:
        config = ChannelConfig.from_dict("C1", {"operators": ["U1"], "operator_full": True})
        ctx = self._ctx(tmp_path, config, "U2")
        assert ctx.operator is False
        assert ctx.operator_full is False

    def test_delegation_turn_receives_operator_guideline_context(self, tmp_path: Path) -> None:
        """A delegated controller-bot turn gets operator tools and so needs OPERATOR_NOTE.

        Looking only at the operators list would give it execution tools with a read-only note.
        """
        config = ChannelConfig.from_dict("C1", {"operator_full": True})
        pipeline, deps = build_pipeline(
            responses=[ok_response()], channels={"C1": config}, tmp_path=tmp_path,
        )
        access = deps["access"]

        def delegated_principal(channel: str, user: str, message_ts: str = "") -> Principal:
            return Principal(
                user_id=user, channel=channel, trust=TrustLevel.GENERAL,
                is_direct_message=False, is_controller=True, delegated=True,
            )

        access.principal_for = delegated_principal
        pipeline.handle(make_ctx(channel="C1", user="U0PEER"))
        ctx = deps["composer"].contexts[0]
        assert ctx.operator is True
        assert ctx.operator_full is True

    def test_undelegated_controller_bot_is_operator_like_human(self, tmp_path: Path) -> None:
        # # A controller bot is treated like an ordinary user. On a channel with operators "*" it is an operator.
        config = ChannelConfig.from_dict("C1", {"operators": ["*"], "operator_full": True})
        pipeline, deps = build_pipeline(
            responses=[ok_response()], channels={"C1": config}, tmp_path=tmp_path,
        )

        def controller_principal(channel: str, user: str, message_ts: str = "") -> Principal:
            return Principal(
                user_id=user, channel=channel, trust=TrustLevel.GENERAL,
                is_direct_message=False, is_controller=True,
            )

        deps["access"].principal_for = controller_principal
        pipeline.handle(make_ctx(channel="C1", user="U0PEER"))
        ctx = deps["composer"].contexts[0]
        assert ctx.operator is True
        assert ctx.operator_full is True
