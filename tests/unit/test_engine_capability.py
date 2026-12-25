"""Declared guarantees per engine.

Enforcement differs: claude uses an exact --allowedTools list, codex a sandbox mode, agy
--dangerously-skip-permissions (no restriction).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_engine import RecordingEngine, claude_profile, gemini_profile, profile_with, request

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import Engine
from slack_cli_agent.engine.capability import (
    TOOL_AXIS,
    EngineCapabilities,
    ExecutionIsolation,
    ExecutionRequirements,
    InstructionBoundary,
    ToolRestriction,
)
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.runner import CAPABILITY_KIND, EngineRunner, FallbackEngine
from slack_cli_agent.engine.switcher import EngineSwitcher
from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.observability.audit import INCIDENT_KINDS, IncidentKind

SETTINGS = RuntimeSettings()


def codex_profile(tmp_path: Path, **options: Any) -> Profile:
    primary: dict[str, Any] = {"type": "codex", "binary": "codex", "model": "gpt-5"}
    if options:
        primary["options"] = options
    return profile_with(primary, tmp_path=tmp_path)


class TestAxesLookedAtSeparately:
    def test_three_axes_are_declared_independently(self) -> None:
        assurance = EngineCapabilities(
            tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
            execution_isolation=ExecutionIsolation.NONE,
            instruction_boundary=InstructionBoundary.NATIVE,
        )
        assert assurance.tool_restriction is ToolRestriction.EXACT_ALLOWLIST
        assert assurance.execution_isolation is ExecutionIsolation.NONE


class TestComparisonAgainstRequirement:
    def _requirement(self, **kw: Any) -> ExecutionRequirements:
        return ExecutionRequirements(**kw)

    def test_no_requirement_lets_any_engine_pass(self) -> None:
        nothing = EngineCapabilities(
            ToolRestriction.NONE, ExecutionIsolation.NONE, InstructionBoundary.UNAVAILABLE
        )
        assert self._requirement().unmet(nothing) == ()

    def test_weaker_than_requirement_returns_that_axis(self) -> None:
        actual = EngineCapabilities(
            ToolRestriction.NONE, ExecutionIsolation.NONE, InstructionBoundary.UNAVAILABLE
        )
        requirement = self._requirement(tool_restriction=ToolRestriction.EXACT_ALLOWLIST)
        assert requirement.unmet(actual) == ("tool_restriction",)

    def test_stronger_than_requirement_passes(self) -> None:
        actual = EngineCapabilities(
            ToolRestriction.EXACT_ALLOWLIST, ExecutionIsolation.NONE, InstructionBoundary.NATIVE
        )
        requirement = self._requirement(tool_restriction=ToolRestriction.COARSE_SANDBOX)
        assert requirement.unmet(actual) == ()

    def test_it_returns_all_the_axes_it_could_not_match(self) -> None:
        actual = EngineCapabilities(
            ToolRestriction.NONE, ExecutionIsolation.NONE, InstructionBoundary.UNAVAILABLE
        )
        requirement = self._requirement(
            tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
            execution_isolation=ExecutionIsolation.READONLY_SANDBOX,
            instruction_boundary=InstructionBoundary.NATIVE,
        )
        assert requirement.unmet(actual) == (
            "tool_restriction",
            "execution_isolation",
            "instruction_boundary",
        )

    def test_relaxation_target_axes_default_to_empty(self) -> None:
        assert self._requirement().downgradable_axes == frozenset()

    def test_relaxation_applies_only_to_explicit_axes(self) -> None:
        requirement = self._requirement(
            tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
            execution_isolation=ExecutionIsolation.READONLY_SANDBOX,
            downgradable_axes=frozenset({TOOL_AXIS}),
        )
        actual = EngineCapabilities(
            ToolRestriction.NONE, ExecutionIsolation.NONE, InstructionBoundary.NATIVE
        )
        assert requirement.downgraded(requirement.unmet(actual)) == ()

    def test_when_every_unmet_axis_is_a_relaxation_target_it_returns_those_axes(self) -> None:
        requirement = self._requirement(
            tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
            downgradable_axes=frozenset({TOOL_AXIS}),
        )
        actual = EngineCapabilities(
            ToolRestriction.NONE, ExecutionIsolation.NONE, InstructionBoundary.NATIVE
        )
        assert requirement.downgraded(requirement.unmet(actual)) == (TOOL_AXIS,)


class TestPerEngineDeclaration:
    def test_claude_enforces_allowlist_exactly(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        assurance = engine.capabilities_for(request(tools=ToolSelection.allow(["Read", "Grep"])))
        assert assurance.tool_restriction is ToolRestriction.EXACT_ALLOWLIST
        assert assurance.instruction_boundary is InstructionBoundary.NATIVE

    def test_claude_too_has_no_tool_restriction_when_allowlist_empty(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        assurance = engine.capabilities_for(request(tools=ToolSelection.unrestricted()))
        assert assurance.tool_restriction is ToolRestriction.NONE

    def test_claude_has_no_filesystem_isolation(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(claude_profile(tmp_path), SETTINGS)
        assert engine.capabilities_for(request()).execution_isolation is ExecutionIsolation.NONE

    def test_agy_assures_neither_tools_nor_isolation(self, tmp_path: Path) -> None:
        """The trust boundary is only a marker inside one -p string, not enforcement."""
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        assurance = engine.capabilities_for(request(model="gemini-3.8-flash"))
        assert assurance.tool_restriction is ToolRestriction.NONE
        assert assurance.execution_isolation is ExecutionIsolation.NONE
        assert assurance.instruction_boundary is InstructionBoundary.PROMPT_ONLY

    def test_codex_default_is_workspace_write(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        assurance = engine.capabilities_for(request(model="gpt-5", tools=ToolSelection.unrestricted()))
        assert assurance.execution_isolation is ExecutionIsolation.WORKSPACE_WRITE
        assert assurance.tool_restriction is ToolRestriction.COARSE_SANDBOX

    def test_codex_explicit_full_access_has_no_isolation(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path, sandbox="danger-full-access"), SETTINGS)
        assurance = engine.capabilities_for(request(model="gpt-5", tools=ToolSelection.unrestricted()))
        assert assurance.execution_isolation is ExecutionIsolation.NONE
        assert assurance.tool_restriction is ToolRestriction.NONE

    def test_codex_explicit_full_access_builds_no_approve_flag(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path, sandbox="danger-full-access"), SETTINGS)
        cmd = engine.build_command(request(model="gpt-5", tools=ToolSelection.unrestricted()))
        assert 'sandbox_mode="danger-full-access"' in cmd
        assert "--approve-for-me" not in cmd

    def test_gemini_skips_permissions_and_claims_no_isolation(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(request(model="gemini-3.8-flash"))
        assert "--dangerously-skip-permissions" in cmd
        caps = engine.capabilities_for(request(model="gemini-3.8-flash"))
        assert caps.execution_isolation is ExecutionIsolation.NONE

    def test_codex_read_only_profile_assures_isolation(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path, sandbox="read-only"), SETTINGS)
        assurance = engine.capabilities_for(request(model="gpt-5"))
        assert assurance.execution_isolation is ExecutionIsolation.READONLY_SANDBOX
        assert assurance.tool_restriction is ToolRestriction.COARSE_SANDBOX

    def test_codex_workspace_write_is_weaker_than_read_only(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path, sandbox="workspace-write"), SETTINGS)
        assurance = engine.capabilities_for(request(model="gpt-5", tools=ToolSelection.unrestricted()))
        assert assurance.execution_isolation is ExecutionIsolation.WORKSPACE_WRITE
        requirement = ExecutionRequirements(execution_isolation=ExecutionIsolation.READONLY_SANDBOX)
        assert requirement.unmet(assurance) == ("execution_isolation",)

    def test_codex_guideline_boundary_is_native(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        assert engine.capabilities_for(request(model="gpt-5")).instruction_boundary is (
            InstructionBoundary.NATIVE
        )


class TestMissingDeclarationBlocked:
    @pytest.mark.parametrize("engine_cls", [ClaudeEngine, CodexEngine, GeminiEngine])
    def test_every_engine_declares_its_assurance(self, engine_cls: type[Engine]) -> None:
        assert isinstance(engine_cls.capabilities, EngineCapabilities), engine_cls




class _audit:
    def __init__(self) -> None:
        self.audit_records: list[tuple[str, dict[str, Any]]] = []

    def record(self, kind: str, *, channel: str = "", thread_ts: str = "", **fields: Any) -> None:
        self.audit_records.append((kind, fields))

    @property
    def assurance_record(self) -> list[tuple[str, dict[str, Any]]]:
        return [(kind, field) for kind, field in self.audit_records if kind == "capability"]


class _record_failure_audit:

    def __init__(self) -> None:
        self.attempt: list[str] = []

    def record(self, kind: str, *, channel: str = "", thread_ts: str = "", **fields: Any) -> None:
        self.attempt.append(kind)
        raise OSError("감사 파일을 쓰지 못했다")


class TestGuaranteeLeftInAudit:
    def _runs(self, tmp_path: Path, audit: _audit, **request_fields: Any) -> None:
        from test_engine import FakeCompleted, RecordingEngine, pass_policy

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        runner = EngineRunner(
            SETTINGS,
            subprocess_runner=lambda cmd, cwd, timeout, env=None: FakeCompleted(
                stdout="답변", returncode=0
            ),
            environment_policy=pass_policy(),
            audit=audit,
        )
        runner.run(engine, request(**request_fields))

    def test_it_leaves_the_requirement_and_actual_assurance_of_every_request(self, tmp_path: Path) -> None:
        audit = _audit()
        self._runs(
            tmp_path,
            audit,
            requirements=ExecutionRequirements(tool_restriction=ToolRestriction.EXACT_ALLOWLIST),
        )
        [(kind, field)] = audit.assurance_record
        assert kind == CAPABILITY_KIND
        assert field["required"]["tool_restriction"] == "exact_allowlist"
        assert field["actual"]["tool_restriction"] == "none"
        assert field["engine"] == "fake"

    def test_it_also_leaves_the_axes_it_could_not_match(self, tmp_path: Path) -> None:
        audit = _audit()
        self._runs(
            tmp_path,
            audit,
            requirements=ExecutionRequirements(
                tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
                instruction_boundary=InstructionBoundary.NATIVE,
            ),
        )
        assert audit.assurance_record[0][1]["unmet"] == ["tool_restriction", "instruction_boundary"]

    def test_records_which_policy_set_this_requirement(self, tmp_path: Path) -> None:
        audit = _audit()
        self._runs(
            tmp_path,
            audit,
            requirements=ExecutionRequirements(
                tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
                downgradable_axes=frozenset({TOOL_AXIS}),
                policy="audited",
            ),
        )
        field = audit.assurance_record[0][1]
        assert field["policy"] == "audited"

    def test_records_distinguishing_case_where_relaxation_was_actually_applied(self, tmp_path: Path) -> None:
        audit = _audit()
        self._runs(
            tmp_path,
            audit,
            requirements=ExecutionRequirements(
                tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
                downgradable_axes=frozenset({TOOL_AXIS}),
                policy="audited",
            ),
        )
        assert audit.assurance_record[0][1]["downgrade_authorized"] is True

    def test_a_request_that_met_the_assurance_is_not_counted_as_a_relaxation(self, tmp_path: Path) -> None:
        audit = _audit()
        self._runs(
            tmp_path,
            audit,
            requirements=ExecutionRequirements(
                tool_restriction=ToolRestriction.NONE,
                downgradable_axes=frozenset({TOOL_AXIS}),
                policy="audited",
            ),
        )
        assert audit.assurance_record[0][1]["downgrade_authorized"] is False

    @pytest.mark.parametrize(
        ("requirement", "expected"),
        [
            (ExecutionRequirements(), "compatible"),
            (
                ExecutionRequirements(
                    tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
                    downgradable_axes=frozenset({TOOL_AXIS}),
                ),
                "downgraded",
            ),
            (
                ExecutionRequirements(tool_restriction=ToolRestriction.EXACT_ALLOWLIST),
                "blocked",
            ),
        ],
    )
    def test_how_this_request_ended_remains_as_one_value(
        self, tmp_path: Path, requirement: ExecutionRequirements, expected: str
    ) -> None:
        audit = _audit()
        self._runs(tmp_path, audit, requirements=requirement)
        assert audit.assurance_record[0][1]["outcome"] == expected

    def test_actual_assurance_remains_even_without_requirement(self, tmp_path: Path) -> None:
        audit = _audit()
        self._runs(tmp_path, audit)
        [(_, field)] = audit.assurance_record
        assert field["required"] == {}
        assert field["unmet"] == []

    def test_execution_stays_as_is_even_without_audit(self, tmp_path: Path) -> None:
        from test_engine import FakeCompleted, RecordingEngine, pass_policy

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        runner = EngineRunner(
            SETTINGS,
            subprocess_runner=lambda cmd, cwd, timeout, env=None: FakeCompleted(
                stdout="답변", returncode=0
            ),
            environment_policy=pass_policy(),
        )
        assert runner.run(engine, request()).ok is True


class TestFallbackReportsGuaranteeOfActuallyRunningEngine:
    def _fallback(self, tmp_path: Path) -> FallbackEngine:
        from engine_support import named
        from test_engine import RecordingEngine, pass_policy

        profile = claude_profile(tmp_path)
        primary = ClaudeEngine(profile, SETTINGS)
        secondary = named(RecordingEngine, "gemini", capabilities=GeminiEngine.capabilities)(profile, SETTINGS)
        runner = EngineRunner(SETTINGS, environment_policy=pass_policy())
        return FallbackEngine(primary, secondary, EngineSwitcher(tmp_path / "engine_state.json"), runner)

    def test_returns_secondary_assurance_when_moved_to_secondary(self, tmp_path: Path) -> None:
        fallback = self._fallback(tmp_path)
        assert fallback.capabilities_for(request()) == ClaudeEngine.capabilities
        fallback.switcher.begin_switch("weekly limit", engine_name="gemini")
        fallback.switcher.approve()
        assert fallback.capabilities_for(request()) == GeminiEngine.capabilities

    def test_emits_engine_name_to_run_this_turn_as_switch_state(self, tmp_path: Path) -> None:
        fallback = self._fallback(tmp_path)
        assert fallback.name == "fallback" and fallback.serving_name() == "claude"
        fallback.switcher.begin_switch("weekly limit", engine_name="gemini")
        fallback.switcher.approve()
        assert fallback.serving_name() == "gemini"
        assert ClaudeEngine(claude_profile(tmp_path), SETTINGS).serving_name() == "claude"


class _stop_now(Exception):
    pass


class TestFallbackPassesRequestRequirementAsIs:
    def _fallback(self, tmp_path: Path) -> tuple[FallbackEngine, Any]:
        from engine_support import named
        from test_engine import RecordingEngine, pass_policy, profile_with

        profile = profile_with(
            {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            {"type": "gemini", "binary": "agy", "model": "gemini-3.8-flash"},
            tmp_path=tmp_path,
        )
        primary = ClaudeEngine(profile, SETTINGS)
        secondary_kind = named(RecordingEngine, "gemini", capabilities=GeminiEngine.capabilities)
        secondary = secondary_kind(profile, SETTINGS)
        runner = EngineRunner(SETTINGS, environment_policy=pass_policy())
        fallback = FallbackEngine(primary, secondary, EngineSwitcher(tmp_path / "engine_state.json"), runner)
        return fallback, secondary

    def test_does_not_drop_requirement_when_handing_to_secondary(self, tmp_path: Path) -> None:
        fallback, _ = self._fallback(tmp_path)
        requirement = ExecutionRequirements(tool_restriction=ToolRestriction.EXACT_ALLOWLIST)
        received: list[Any] = []

        def keeps_received(engine: Any, req: Any) -> Any:
            received.append(req)
            raise _stop_now()

        fallback.runner.run = keeps_received  # type: ignore[assignment,method-assign]
        with pytest.raises(_stop_now):
            fallback._run_secondary(request(requirements=requirement))
        assert received[0].requirements == requirement

    def test_does_not_drop_delegation_mark_when_handing_to_secondary(self, tmp_path: Path) -> None:
        fallback, _ = self._fallback(tmp_path)
        received: list[Any] = []

        def keeps_received(engine: Any, req: Any) -> Any:
            received.append(req)
            raise _stop_now()

        fallback.runner.run = keeps_received  # type: ignore[assignment,method-assign]
        with pytest.raises(_stop_now):
            fallback._run_secondary(request(delegated=True))
        assert received[0].delegated is True

    def test_does_not_execute_when_secondary_cannot_meet_requirement(self, tmp_path: Path) -> None:
        fallback, secondary = self._fallback(tmp_path)
        requirement = ExecutionRequirements(tool_restriction=ToolRestriction.EXACT_ALLOWLIST)
        response = fallback._run_secondary(request(requirements=requirement))
        assert response.ok is False
        assert secondary.built == [], "명령을 만들었다는 것은 실행 경로에 들어갔다는 뜻이다"


class TestAuditKinds:
    def test_an_assurance_record_is_not_counted_as_an_incident(self) -> None:
        assert IncidentKind.CAPABILITY not in INCIDENT_KINDS




class _prepared_record_engine(RecordingEngine):

    capabilities = EngineCapabilities(tool_restriction=ToolRestriction.NONE)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.prepare_call = 0

    def prepare(self, request: Any) -> None:
        self.prepare_call += 1


class TestBlocksBeforeRunIfToolLimitCannotBeMet:
    def _runs(self, tmp_path: Path, audit: Any = None, **request_fields: Any) -> tuple[Any, Any, list[int]]:
        from test_engine import FakeCompleted, pass_policy

        execution = []
        engine = _prepared_record_engine(claude_profile(tmp_path), SETTINGS)

        def process(cmd: Any, cwd: Any, timeout: Any, env: Any = None) -> Any:
            execution.append(1)
            return FakeCompleted(stdout="답변", returncode=0)

        runner = EngineRunner(
            SETTINGS,
            subprocess_runner=process,
            environment_policy=pass_policy(),
            audit=audit,
        )
        return runner.run(engine, request(**request_fields)), engine, execution

    def test_returns_failure_without_starting_a_process(self, tmp_path: Path) -> None:
        response, engine, execution = self._runs(
            tmp_path,
            requirements=ExecutionRequirements(tool_restriction=ToolRestriction.EXACT_ALLOWLIST),
        )
        assert response.ok is False
        assert response.failure_reason == "capability_unmet"
        assert response.failure_detail is not None
        assert response.failure_detail.code == "tool_restriction"
        assert execution == []
        assert engine.built == []

    def test_a_blocked_response_also_carries_the_request_model(self, tmp_path: Path) -> None:
        response, _, _ = self._runs(
            tmp_path,
            model="claude-opus-5",
            requirements=ExecutionRequirements(tool_restriction=ToolRestriction.EXACT_ALLOWLIST),
        )
        assert response.model_asked == "claude-opus-5"

    def test_prepare_has_no_side_effects_either(self, tmp_path: Path) -> None:
        _, engine, _ = self._runs(
            tmp_path,
            requirements=ExecutionRequirements(tool_restriction=ToolRestriction.EXACT_ALLOWLIST),
        )
        assert engine.prepare_call == 0

    def test_explicit_relaxation_executes_as_is(self, tmp_path: Path) -> None:
        response, _, execution = self._runs(
            tmp_path,
            audit=_audit(),
            requirements=ExecutionRequirements(
                tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
                downgradable_axes=frozenset({TOOL_AXIS}),
            ),
        )
        assert response.ok is True
        assert execution == [1]

    def test_without_a_place_to_audit_relaxation_is_not_accepted(self, tmp_path: Path) -> None:
        response, engine, execution = self._runs(
            tmp_path,
            audit=None,
            requirements=ExecutionRequirements(
                tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
                downgradable_axes=frozenset({TOOL_AXIS}),
            ),
        )
        assert response.ok is False
        assert execution == []
        assert engine.prepare_call == 0

    def test_does_not_accept_relaxation_when_recording_fails(self, tmp_path: Path) -> None:
        audit = _record_failure_audit()
        response, engine, execution = self._runs(
            tmp_path,
            audit=audit,
            requirements=ExecutionRequirements(
                tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
                downgradable_axes=frozenset({TOOL_AXIS}),
            ),
        )
        assert audit.attempt.count("capability") == 1
        assert response.ok is False
        assert execution == []
        assert engine.prepare_call == 0

    def test_record_failure_shows_in_guidance_text(self, tmp_path: Path) -> None:
        response, _, _ = self._runs(
            tmp_path,
            audit=_record_failure_audit(),
            requirements=ExecutionRequirements(
                tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
                downgradable_axes=frozenset({TOOL_AXIS}),
            ),
        )
        assert "감사 기록을 남기지 못해" in response.body

    def test_request_meeting_requirement_still_executes_even_if_recording_fails(self, tmp_path: Path) -> None:
        response, _, execution = self._runs(
            tmp_path,
            audit=_record_failure_audit(),
            requirements=ExecutionRequirements(),
        )
        assert response.ok is True
        assert execution == [1]

    def test_record_comes_before_prepare(self, tmp_path: Path) -> None:
        audit = _audit()
        _, engine, _ = self._runs(
            tmp_path,
            audit=audit,
            requirements=ExecutionRequirements(
                tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
                downgradable_axes=frozenset({TOOL_AXIS}),
            ),
        )
        assert engine.prepare_call == 1
        assert len(audit.assurance_record) == 1

    def test_relaxation_record_remains_as_fact_at_approval_time(self, tmp_path: Path) -> None:
        audit = _audit()
        self._runs(
            tmp_path,
            audit=audit,
            requirements=ExecutionRequirements(
                tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
                downgradable_axes=frozenset({TOOL_AXIS}),
            ),
        )
        _, field = audit.assurance_record[0]
        assert field["downgrade_authorized"] is True
        assert "downgrade_applied" not in field

    def test_missing_audit_path_shows_in_the_guidance_text(self, tmp_path: Path) -> None:
        response, _, _ = self._runs(
            tmp_path,
            audit=None,
            requirements=ExecutionRequirements(
                tool_restriction=ToolRestriction.EXACT_ALLOWLIST,
                downgradable_axes=frozenset({TOOL_AXIS}),
            ),
        )
        assert "감사 기록기가 구성되지 않아" in response.body

    def test_block_without_relaxation_request_has_no_audit_phrase(self, tmp_path: Path) -> None:
        response, _, _ = self._runs(
            tmp_path,
            audit=None,
            requirements=ExecutionRequirements(tool_restriction=ToolRestriction.EXACT_ALLOWLIST),
        )
        assert response.ok is False
        assert "감사 기록기" not in response.body

    def test_also_blocks_axes_other_than_tools(self, tmp_path: Path) -> None:
        response, _, execution = self._runs(
            tmp_path,
            requirements=ExecutionRequirements(
                execution_isolation=ExecutionIsolation.READONLY_SANDBOX,
                instruction_boundary=InstructionBoundary.NATIVE,
            ),
        )
        assert response.ok is False
        assert execution == []

    def test_guidance_text_uses_no_internal_identifier(self, tmp_path: Path) -> None:
        response, _, _ = self._runs(
            tmp_path,
            requirements=ExecutionRequirements(tool_restriction=ToolRestriction.EXACT_ALLOWLIST),
        )
        assert "exact_allowlist" not in response.body
        assert "허용된 도구 목록" in response.body

    def test_the_blocked_axis_stays_as_a_value_the_audit_reads(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.base import KNOWN_DETAIL_CODES

        response, _, _ = self._runs(
            tmp_path,
            requirements=ExecutionRequirements(
                execution_isolation=ExecutionIsolation.READONLY_SANDBOX,
            ),
        )
        assert response.failure_detail is not None
        assert response.failure_detail.code in KNOWN_DETAIL_CODES

    def test_it_states_the_axes_it_could_not_match_in_the_guidance(self, tmp_path: Path) -> None:
        response, _, _ = self._runs(
            tmp_path,
            requirements=ExecutionRequirements(
                execution_isolation=ExecutionIsolation.READONLY_SANDBOX,
            ),
        )
        assert (response.failure_detail.code if response.failure_detail else "") == "execution_isolation"
        assert "격리" in response.body

    def test_it_only_requires_the_matched_axes_and_runs_as_is(self, tmp_path: Path) -> None:
        response, _, execution = self._runs(
            tmp_path,
            requirements=ExecutionRequirements(
                execution_isolation=ExecutionIsolation.NONE,
            ),
        )
        assert response.ok is True
        assert execution == [1]

    def test_no_requirement_executes_as_is(self, tmp_path: Path) -> None:
        response, _, execution = self._runs(tmp_path)
        assert response.ok is True
        assert execution == [1]

    def test_the_audit_record_is_left_even_when_blocking(self, tmp_path: Path) -> None:
        audit = _audit()
        self._runs(
            tmp_path,
            audit,
            requirements=ExecutionRequirements(tool_restriction=ToolRestriction.EXACT_ALLOWLIST),
        )
        [(kind, field)] = audit.assurance_record
        assert kind == CAPABILITY_KIND
        assert field["unmet"] == ["tool_restriction"]

    def test_block_reason_is_a_known_code(self, tmp_path: Path) -> None:
        response, _, _ = self._runs(
            tmp_path,
            requirements=ExecutionRequirements(tool_restriction=ToolRestriction.EXACT_ALLOWLIST),
        )
        assert response.failure_detail is not None
        assert "unknown" not in str(response.failure_detail)


class TestSwitchApprovalNoticeSaysRequirementFulfillment:
    def _switches(self, tmp_path: Path, requirement: ExecutionRequirements) -> dict[str, Any]:
        from engine_support import named
        from test_engine import FakeCompleted, RecordingEngine, pass_policy, profile_with, request

        from slack_cli_agent.engine.base import EngineResponse

        limit = EngineResponse(
            ok=False, body="한도 소진", session_id=None, model_actual=None,
            elapsed=0, turns=None, usage=None, failure_reason="usage_limit",
        )
        profile = profile_with(
            {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            {"type": "gemini", "binary": "agy", "model": "gemini-3.8-flash"},
            tmp_path=tmp_path,
        )
        primary = named(RecordingEngine, "claude", capabilities=ClaudeEngine.capabilities)(
            profile, SETTINGS, response=limit
        )
        secondary = named(RecordingEngine, "gemini", capabilities=GeminiEngine.capabilities)(
            profile, SETTINGS
        )
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        runner = EngineRunner(
            SETTINGS,
            subprocess_runner=lambda cmd, cwd, timeout, env=None: FakeCompleted(
                stdout="답변", returncode=0
            ),
            environment_policy=pass_policy(),
        )
        FallbackEngine(primary, secondary, switcher, runner).run(request(requirements=requirement))
        return switcher.load()

    def test_writes_in_guidance_when_secondary_cannot_meet_requirement(self, tmp_path: Path) -> None:
        state = self._switches(
            tmp_path,
            ExecutionRequirements(tool_restriction=ToolRestriction.EXACT_ALLOWLIST),
        )
        assert "도구 제한" in state["probe_detail"]

    def test_meeting_requirement_writes_no_such_statement(self, tmp_path: Path) -> None:
        state = self._switches(tmp_path, ExecutionRequirements())
        assert "도구 제한" not in state["probe_detail"]


class TestGuaranteeRecordKeepsCorrelationKey:
    def _runs(self, tmp_path: Path, audit: _audit, **request_fields: Any) -> None:
        from test_engine import FakeCompleted, RecordingEngine, pass_policy

        engine = RecordingEngine(claude_profile(tmp_path), SETTINGS)
        runner = EngineRunner(
            SETTINGS,
            subprocess_runner=lambda cmd, cwd, timeout, env=None: FakeCompleted(
                stdout="답변", returncode=0
            ),
            environment_policy=pass_policy(),
            audit=audit,
        )
        runner.run(engine, request(**request_fields))

    def test_request_keys_remain_as_is(self, tmp_path: Path) -> None:
        audit = _audit()
        self._runs(tmp_path, audit, request_id="req-1")
        assert audit.assurance_record[0][1]["request_id"] == "req-1"

    def test_no_key_leaves_blank_value(self, tmp_path: Path) -> None:
        audit = _audit()
        self._runs(tmp_path, audit)
        assert audit.assurance_record[0][1]["request_id"] == ""


class TestFallbackAttemptAlsoGroupedByKey:
    def test_does_not_drop_key_when_handing_to_secondary(self, tmp_path: Path) -> None:
        from engine_support import named
        from test_engine import RecordingEngine, pass_policy, profile_with

        profile = profile_with(
            {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            {"type": "gemini", "binary": "agy", "model": "gemini-3.8-flash"},
            tmp_path=tmp_path,
        )
        secondary_kind = named(RecordingEngine, "gemini", capabilities=GeminiEngine.capabilities)
        fallback = FallbackEngine(
            ClaudeEngine(profile, SETTINGS), secondary_kind(profile, SETTINGS),
            EngineSwitcher(tmp_path / "engine_state.json"),
            EngineRunner(SETTINGS, environment_policy=pass_policy()),
        )
        received: list[Any] = []

        def keeps_received(engine: Any, req: Any) -> Any:
            received.append(req)
            raise _stop_now()

        fallback.runner.run = keeps_received  # type: ignore[assignment,method-assign]
        with pytest.raises(_stop_now):
            fallback._run_secondary(request(request_id="req-9"))
        assert received[0].request_id == "req-9"


class TestAllowlistAxisAlsoChecksMcpBlockUnit:
    """--tools only closes built-in tools; naming any tool of an MCP server leaves that whole server open."""

    def _guarantee(
        self, tmp_path: Path, names: list[str], mcp_servers: dict[str, Any] | None = None
    ) -> EngineCapabilities:
        profile = profile_with(
            {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            tmp_path=tmp_path, mcp_servers=mcp_servers,
        )
        engine = ClaudeEngine(profile, SETTINGS)
        return engine.capabilities_for(request(tools=ToolSelection.allow(names)))

    def test_mcp_server_left_opened_is_lowered_per_server(self, tmp_path: Path) -> None:
        assurance = self._guarantee(
            tmp_path, ["Read", "mcp__jira__jira_search"],
            {"jira": {"command": "jira-mcp"}, "github": {"command": "gh-mcp"}},
        )
        assert assurance.tool_restriction is ToolRestriction.SERVER_SCOPED_ALLOWLIST

    def test_closing_mcp_wholesale_gives_exact_allowlist(self, tmp_path: Path) -> None:
        assurance = self._guarantee(tmp_path, ["Read"], {"jira": {"command": "jira-mcp"}})
        assert assurance.tool_restriction is ToolRestriction.EXACT_ALLOWLIST

    def test_exact_allowlist_if_no_attached_server(self, tmp_path: Path) -> None:
        assurance = self._guarantee(tmp_path, ["Read"])
        assert assurance.tool_restriction is ToolRestriction.EXACT_ALLOWLIST

    def test_disabled_servers_are_not_counted_as_opened_servers(self, tmp_path: Path) -> None:
        assurance = self._guarantee(
            tmp_path, ["mcp__jira__jira_search"],
            {"jira": {"command": "jira-mcp", "disabled": True}},
        )
        assert assurance.tool_restriction is ToolRestriction.EXACT_ALLOWLIST

    @pytest.mark.parametrize("name", ["jira", "mcp__jira__*"])
    def test_whole_server_request_is_server_scoped_in_either_form(self, tmp_path: Path, name: str) -> None:
        assurance = self._guarantee(tmp_path, ["Read", name], {"jira": {"command": "jira-mcp"}})
        assert assurance.tool_restriction is ToolRestriction.SERVER_SCOPED_ALLOWLIST

    @pytest.mark.parametrize("name", ["jira", "mcp__jira__*"])
    def test_whole_server_request_carries_the_same_tool_arguments(self, tmp_path: Path, name: str) -> None:
        profile = profile_with(
            {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            tmp_path=tmp_path, mcp_servers={"jira": {"command": "jira-mcp"}, "github": {"command": "gh-mcp"}},
        )
        footprint = ClaudeEngine(profile, SETTINGS).footprint_for(request(tools=ToolSelection.allow(["Read", name])))
        assert footprint.tools_allowed == ("Read", "mcp__jira__*", "ToolSearch")
        assert footprint.tools_builtin == ("Read", "ToolSearch")
        assert footprint.tools_disallowed == ("mcp__github__*",)

    def test_server_scope_cannot_meet_exact_allowlist_requirement(self, tmp_path: Path) -> None:
        assurance = self._guarantee(
            tmp_path, ["mcp__jira__jira_search"], {"jira": {"command": "jira-mcp"}}
        )
        requirement = ExecutionRequirements(tool_restriction=ToolRestriction.EXACT_ALLOWLIST)
        assert requirement.unmet(assurance) == ("tool_restriction",)

    def test_server_scope_is_also_stricter_than_sandbox_level(self) -> None:
        assurance = EngineCapabilities(tool_restriction=ToolRestriction.SERVER_SCOPED_ALLOWLIST)
        requirement = ExecutionRequirements(tool_restriction=ToolRestriction.COARSE_SANDBOX)
        assert requirement.unmet(assurance) == ()

    def test_has_human_readable_name(self) -> None:
        from slack_cli_agent.engine.runner import LEVEL_NAMES

        assert LEVEL_NAMES[ToolRestriction.SERVER_SCOPED_ALLOWLIST] == "허용 목록, MCP 는 서버 단위"


class TestStartupVerdictAlsoChecksMcpServers:
    """configured_capabilities must account for profile MCP servers, or it disagrees with capabilities_for."""

    def _profile(self, tmp_path: Path, mcp_servers: dict[str, Any] | None = None) -> Profile:
        return profile_with(
            {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
            tmp_path=tmp_path, mcp_servers=mcp_servers,
        )

    def test_exact_allowlist_if_no_attached_server(self, tmp_path: Path) -> None:
        profile = self._profile(tmp_path)
        assurance = ClaudeEngine.configured_capabilities(profile.primary_engine, profile.mcp_servers)
        assert assurance.tool_restriction is ToolRestriction.EXACT_ALLOWLIST

    def test_drops_to_server_scope_if_server_attached(self, tmp_path: Path) -> None:
        profile = self._profile(tmp_path, {"jira": {"command": "jira-mcp"}})
        assurance = ClaudeEngine.configured_capabilities(profile.primary_engine, profile.mcp_servers)
        assert assurance.tool_restriction is ToolRestriction.SERVER_SCOPED_ALLOWLIST

    def test_with_only_disabled_servers_it_is_an_exact_allowlist(self, tmp_path: Path) -> None:
        profile = self._profile(tmp_path, {"jira": {"command": "jira-mcp", "disabled": True}})
        assurance = ClaudeEngine.configured_capabilities(profile.primary_engine, profile.mcp_servers)
        assert assurance.tool_restriction is ToolRestriction.EXACT_ALLOWLIST

    def test_engine_not_accepting_mcp_unchanged_even_with_server(self, tmp_path: Path) -> None:
        profile = profile_with(
            {"type": "codex", "binary": "codex", "model": "gpt-5",
             "options": {"sandbox": "read-only"}},
            tmp_path=tmp_path, mcp_servers={"jira": {"command": "jira-mcp"}},
        )
        assurance = CodexEngine.configured_capabilities(profile.primary_engine, profile.mcp_servers)
        assert assurance.tool_restriction is ToolRestriction.COARSE_SANDBOX
