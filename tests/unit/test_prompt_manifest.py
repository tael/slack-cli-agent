"""The composed system prompt is identifiable per turn: section names and a hash
reach the audit, and the engine runner hands the hook a manifest file."""

from __future__ import annotations

import hashlib
from pathlib import Path

import test_prompt
from test_prompt import OWNER, base_sections, write

from slack_cli_agent.prompt.composer import SystemPromptComposer
from slack_cli_agent.prompt.flow_sections import MainAckSection
from slack_cli_agent.prompt.knowledge import KnowledgeLoader
from slack_cli_agent.prompt.sections import CompositionContext

library = test_prompt.library
prompts_dir = test_prompt.prompts_dir


def _composer(tmp_path: Path, library, extra: list | None = None) -> SystemPromptComposer:
    (tmp_path / "persona" / "knowledge").mkdir(parents=True, exist_ok=True)
    write(tmp_path / "persona" / "PERSONA.md", "persona body")
    loader = KnowledgeLoader(tmp_path / "persona" / "PERSONA.md", tmp_path / "persona" / "knowledge")
    return SystemPromptComposer(library, loader, base_sections() + (extra or []))


def _ctx(**overrides) -> CompositionContext:
    return CompositionContext(principal=OWNER, channel_mode="private", **overrides)


class TestReportNamesSections:
    def test_applied_sections_are_listed_in_order(self, tmp_path: Path, library) -> None:
        _, report = _composer(tmp_path, library).compose_with_report(_ctx())
        assert report.sections[0] == "PersonaSection"
        assert "ChannelModeSection" in report.sections
        assert report.sections.index("PersonaSection") < report.sections.index("ChannelModeSection")

    def test_section_that_does_not_apply_is_absent(self, tmp_path: Path, prompts_dir: Path, library) -> None:
        write(prompts_dir / "main_ack_note.md", "ack rule")
        composer = _composer(tmp_path, library, [MainAckSection(enabled=True)])
        _, off = composer.compose_with_report(_ctx(main_ack=False))
        _, on = composer.compose_with_report(_ctx(main_ack=True))
        assert "MainAckSection" not in off.sections
        assert "MainAckSection" in on.sections

    def test_audit_carries_hash_and_sections(self, tmp_path: Path, library) -> None:
        text, report = _composer(tmp_path, library).compose_with_report(_ctx())
        audit = report.as_audit_dict()
        assert audit["system_prompt_sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
        assert audit["system_prompt_sections"] == list(report.sections)
