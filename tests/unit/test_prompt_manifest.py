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

    def test_section_that_renders_nothing_is_absent(self, tmp_path: Path, library) -> None:
        from slack_cli_agent.prompt.sections import PromptSection

        class EmptySection(PromptSection):
            def applies_to(self, ctx: CompositionContext) -> bool:
                return True

            def render(self, ctx: CompositionContext) -> str:
                return "  "

        _, report = _composer(tmp_path, library, [EmptySection()]).compose_with_report(_ctx())
        assert "EmptySection" not in report.sections

    def test_audit_carries_hash_and_sections(self, tmp_path: Path, library) -> None:
        text, report = _composer(tmp_path, library).compose_with_report(_ctx())
        audit = report.as_audit_dict()
        assert audit["system_prompt_sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
        assert audit["system_prompt_sections"] == list(report.sections)


def _run(tmp_path: Path, manifest_dir: Path | None, source_env: dict | None = None, **overrides) -> dict:
    from test_engine import SETTINGS, FakeCompleted, RecordingEngine, claude_profile, request

    from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
    from slack_cli_agent.engine.runner import EngineRunner

    captured: list[dict] = []

    def fake_subprocess(cmd, cwd, timeout, env=None):
        captured.append(env)
        return FakeCompleted(stdout="answer", returncode=0)

    runner = EngineRunner(
        SETTINGS, subprocess_runner=fake_subprocess,
        environment_policy=ClaudeEnvironmentPolicy("test"),
        source_env={"PATH": "/bin", **(source_env or {})},
        manifest_dir=manifest_dir,
    )
    engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
    runner.run(engine, request(
        budget_report={"system_prompt_sections": ["PersonaSection", "MainAckSection"]}, **overrides,
    ))
    return captured[0]


class TestRunnerManifest:
    def test_opening_turn_writes_the_manifest_and_keeps_it(self, tmp_path: Path) -> None:
        import json

        from slack_cli_agent.engine.turn_files import PROMPT_MANIFEST_ENV, PROMPT_SENT_SHA_ENV

        env = _run(tmp_path, tmp_path / "manifests", system_prompt="rules A", resume=False)
        manifest = json.loads(Path(env[PROMPT_MANIFEST_ENV]).read_text(encoding="utf-8"))
        sha = hashlib.sha256(b"rules A").hexdigest()
        assert manifest["system_prompt"] == "rules A"
        assert manifest["sha256"] == sha
        assert manifest["sections"] == ["PersonaSection", "MainAckSection"]
        assert env[PROMPT_SENT_SHA_ENV] == sha

    def test_resumed_turn_keeps_the_opening_prompt(self, tmp_path: Path) -> None:
        import json

        from slack_cli_agent.engine.turn_files import PROMPT_MANIFEST_ENV, PROMPT_SENT_SHA_ENV

        directory = tmp_path / "manifests"
        _run(tmp_path, directory, system_prompt="rules A", resume=False)
        env = _run(tmp_path, directory, system_prompt="rules B", resume=True)
        manifest = json.loads(Path(env[PROMPT_MANIFEST_ENV]).read_text(encoding="utf-8"))
        assert manifest["system_prompt"] == "rules A"
        assert env[PROMPT_SENT_SHA_ENV] == hashlib.sha256(b"rules B").hexdigest()

    def test_resume_without_manifest_drops_the_inherited_path(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.turn_files import PROMPT_MANIFEST_ENV

        env = _run(
            tmp_path, tmp_path / "manifests", source_env={PROMPT_MANIFEST_ENV: "/tmp/other.json"}, resume=True,
        )
        assert PROMPT_MANIFEST_ENV not in env

    def test_plan_gate_comes_from_the_turn_not_from_an_enclosing_bot_turn(self, tmp_path: Path) -> None:
        outer = {"PLAN_GATE": "3"}
        assert "PLAN_GATE" not in _run(tmp_path, None, source_env=outer, resume=False)
        assert _run(tmp_path, None, source_env=outer, resume=False, engine_env={"PLAN_GATE": "5"})["PLAN_GATE"] == "5"

    def test_no_directory_means_no_manifest(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.turn_files import PROMPT_MANIFEST_ENV

        env = _run(tmp_path, None, resume=False)
        assert PROMPT_MANIFEST_ENV not in env
