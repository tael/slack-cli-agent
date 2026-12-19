"""PromptBudgetReport.section_bytes adds up to the final system prompt's bytes."""

from __future__ import annotations

from pathlib import Path

import pytest
import test_prompt
from test_prompt import OWNER, base_sections, write

from slack_cli_agent.prompt.composer import PromptBudgetReport, SystemPromptComposer
from slack_cli_agent.prompt.knowledge import KnowledgeLoader
from slack_cli_agent.prompt.sections import CompositionContext, PersonaSection

library = test_prompt.library
prompts_dir = test_prompt.prompts_dir


def compose(tmp_path: Path, library, sections=None) -> tuple[str, PromptBudgetReport]:
    persona = tmp_path / "persona"
    (persona / "knowledge").mkdir(parents=True)
    write(persona / "PERSONA.md", "페르소나 본문")
    write(persona / "knowledge" / "_가.md", "지식 가나다")
    composer = SystemPromptComposer(
        library, KnowledgeLoader(persona / "PERSONA.md", persona / "knowledge"),
        sections or base_sections(), budget_bytes=100_000,
    )
    return composer.compose_with_report(CompositionContext(principal=OWNER, channel_mode="private"))


def test_sections_sum_to_system_prompt_bytes(tmp_path: Path, library) -> None:
    text, report = compose(tmp_path, library)
    total = len(text.encode("utf-8"))
    assert report.section_bytes
    assert sum(report.section_bytes.values()) + report.section_bytes_unattributed == total
    assert report.bytes_after == total
    assert "PersonaSection" in report.section_bytes
    assert all(size >= 0 for size in report.section_bytes.values())


def test_format_body_is_charged_once(tmp_path: Path, library) -> None:
    text, report = compose(tmp_path, library)
    assert "<<SLACK_FORMAT>>" not in text
    assert report.section_bytes.get("SlackFormatSection", 0) > 0
    assert list(report.section_bytes)[-1] == "SlackFormatSection"


def test_repeated_section_name_is_numbered(tmp_path: Path, library) -> None:
    _, report = compose(tmp_path, library, [PersonaSection(), PersonaSection()])
    assert list(report.section_bytes) == ["PersonaSection", "PersonaSection#2"]


def test_audit_dict_carries_section_bytes(tmp_path: Path, library) -> None:
    _, report = compose(tmp_path, library)
    audit = report.as_audit_dict()
    assert audit["system_prompt_section_bytes"] == report.section_bytes
    assert audit["system_prompt_section_bytes_unattributed"] == report.section_bytes_unattributed


@pytest.mark.parametrize("key", ["section_bytes"])
def test_manifest_carries_section_bytes(tmp_path: Path, key: str) -> None:
    import json

    from slack_cli_agent.engine.base import EngineRequest
    from slack_cli_agent.engine.turn_files import prompt_manifest_env

    request = EngineRequest(
        prompt="x", resume=False, model="m", effort="low", workdir=tmp_path,
        system_prompt="본문", session_id="s1",
        budget_report={"system_prompt_section_bytes": {"PersonaSection": 6}},
    )
    prompt_manifest_env(request, tmp_path)
    assert json.loads((tmp_path / "s1.json").read_text(encoding="utf-8"))[key] == {"PersonaSection": 6}
