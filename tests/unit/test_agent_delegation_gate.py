from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from pipeline_support import swap

from slack_cli_agent.auth.principal import Principal, TrustLevel, TurnTier
from slack_cli_agent.auth.tools import ToolPolicy
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.guard.delegation import AGENT_DELEGATION_ENV, delegation_from_env
from slack_cli_agent.guard.posttool import parallel_nudge as pn
from slack_cli_agent.guard.pretool import serial_read_guard as srg
from slack_cli_agent.prompt.flow_sections import FlowSection
from slack_cli_agent.prompt.library import PromptLibrary
from slack_cli_agent.prompt.sections import CompositionContext

DELEGATION_ENV = "AGENT_DELEGATION"
_PRINCIPAL = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)


def _ctx(**overrides: object) -> CompositionContext:
    base: dict[str, object] = {
        "principal": _PRINCIPAL,
        "library": PromptLibrary(Path("/does/not/exist")),
        "turn_tier": TurnTier.OWNER.value,
    }
    base.update(overrides)
    return CompositionContext(**base)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _no_ambient_env(monkeypatch: Any) -> None:
    monkeypatch.delenv(DELEGATION_ENV, raising=False)




class TestCanDelegate:
    @pytest.mark.parametrize("names", [("Read", "Agent"), ("Task",), ("Bash", "Agent(lookup)")])
    def test_true_when_agent_or_task_in_allow_list(self, names: tuple[str, ...]) -> None:
        assert ToolSelection.allow(names).can_delegate is True

    @pytest.mark.parametrize("selection", [
        ToolSelection.allow(("Read", "Bash")),
        ToolSelection.allow(("mcp__x__Agent",)),
        ToolSelection.unrestricted(),
        ToolSelection.forbid_all(),
    ])
    def test_absent_or_unclosed_turn_is_false(self, selection: ToolSelection) -> None:
        assert selection.can_delegate is False




class TestFlowSectionDelegation:
    def test_agent_delegation_guidance_present_when_delegation_possible(self) -> None:
        text = FlowSection().render(_ctx(delegation=True))
        assert 'Agent(subagent_type="lookup")' in text
        assert 'Agent(subagent_type="analyst")' in text
        for item in ("범위", "목표", "금지 조건", "반환 형식"):
            assert item in text

    def test_default_value_has_no_delegation_guidance_and_other_sections_stay(self) -> None:
        text = FlowSection().render(_ctx())
        for word in ("subagent_type", "Agent", "lookup", "analyst", "반환 형식", "<<"):
            assert word not in text
        for word in (
            "1. 재해석", "2. 플랜과 도구 결정", "3. 병렬 실행", "4. 결과 검증", "5. 응답 검증",
            "[작업 순서]", "[계획 갱신]",
        ):
            assert word in text
        assert "도구 호출을 묶어 부른다" in text

    def test_delegation_guidance_stays_within_60_lines(self) -> None:
        assert len(FlowSection().render(_ctx(delegation=True)).splitlines()) <= 60




class TestSerialReadGuardReason:
    def test_default_value_has_no_agent_guidance(self) -> None:
        reason = srg.build_reason(6, delegation=False)
        assert reason.startswith(srg.MARKER) and "[계획 갱신]" in reason
        assert "Agent" not in reason and "subagent_type" not in reason
        assert "같은 호출을 그대로 다시 불러라" in reason

    def test_agent_guidance_present_when_delegation_possible(self) -> None:
        reason = srg.build_reason(6, delegation=True)
        assert 'Agent(subagent_type="lookup")' in reason
        assert "같은 호출을 그대로 다시 불러라" in reason

    @pytest.mark.parametrize(("env", "expected"), [(None, False), ("1", True)])
    def test_hook_output_follows_the_environment_variable(
        self, monkeypatch: Any, capsys: Any, env: str | None, expected: bool,
    ) -> None:
        if env:
            monkeypatch.setenv(DELEGATION_ENV, env)
        monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
        monkeypatch.setattr(srg, "decide", lambda data, call=None: ("deny", 6))
        assert srg.main([]) == 0
        out = json.loads(capsys.readouterr().out)
        assert ("Agent(" in out["hookSpecificOutput"]["permissionDecisionReason"]) is expected


def test_delegation_is_read_from_the_environment() -> None:
    assert delegation_from_env({DELEGATION_ENV: "1"}) is True
    assert delegation_from_env({}) is False


class TestParallelNudgeMessage:
    def test_one_wording_that_never_names_agent(self) -> None:
        # Naming a branch count or Agent here steered the model into
        # delegating instead of batching, so both tool sets get one line.
        text = pn.build_message(3, delegation=False)
        assert "Agent" not in text
        assert text == pn.MESSAGE == pn.build_message(3, delegation=True)
        assert "doesn't depend on another's result in this one response" in text




OWNER_TOOLS_WITH_AGENT = ("Bash", "Agent", "Read")
OWNER_TOOLS_WITHOUT_AGENT = ("Bash", "Read")


def _run_owner_turn(
    tmp_path: Path, owner_tools: tuple[str, ...], *, subagents: bool = True,
) -> tuple[Any, Any]:
    from pipeline_builders import FakeComposer, build_pipeline, make_ctx, ok_response

    composer = FakeComposer()
    policy = ToolPolicy(base_tools=("Read",), owner_tools=owner_tools)
    pipeline, deps = build_pipeline(
        responses=[ok_response()], tmp_path=tmp_path, tool_policy=policy, composer=composer,
    )
    swap(pipeline, plan_gate_responses=3)
    pipeline._engine.subagents = subagents
    pipeline.handle(make_ctx(channel="C1", user="UOWNER", ts="1700000001.000100",
                             thread_ts="1700000001.000100"))
    return deps["runner"].calls[0], composer


class TestPipelineDelegation:
    def test_turn_with_agent_loads_delegation_in_environment_and_guideline_context(self, tmp_path: Path) -> None:
        request, composer = _run_owner_turn(tmp_path, OWNER_TOOLS_WITH_AGENT)
        assert request.engine_env.get(DELEGATION_ENV) == "1"
        assert composer.contexts[-1].delegation is True

    def test_turn_without_agent_is_not_loaded(self, tmp_path: Path) -> None:
        request, composer = _run_owner_turn(tmp_path, OWNER_TOOLS_WITHOUT_AGENT)
        assert DELEGATION_ENV not in request.engine_env
        assert composer.contexts[-1].delegation is False

    def test_not_loaded_when_agent_present_but_profile_worker_missing(self, tmp_path: Path) -> None:
        request, composer = _run_owner_turn(tmp_path, OWNER_TOOLS_WITH_AGENT, subagents=False)
        assert DELEGATION_ENV not in request.engine_env
        assert composer.contexts[-1].delegation is False

    def test_delegation_section_remains_in_new_session_retry_prompt(self, tmp_path: Path) -> None:
        from pipeline_builders import (
            FakeComposer,
            build_pipeline,
            fail_response,
            make_ctx,
            ok_response,
        )

        composer = FakeComposer()
        policy = ToolPolicy(base_tools=("Read",), owner_tools=OWNER_TOOLS_WITH_AGENT)
        pipeline, deps = build_pipeline(
            responses=[fail_response("nonzero_exit"), ok_response()],
            tmp_path=tmp_path, tool_policy=policy, composer=composer,
        )
        pipeline._engine.subagents = True
        pipeline.handle(make_ctx(channel="C1", user="UOWNER", ts="1700000001.000100",
                                 thread_ts="1700000001.000100"))

        assert len(deps["runner"].calls) == 2
        assert composer.contexts[-1].delegation is True

    def test_is_in_the_environment_allowlist(self) -> None:
        assert DELEGATION_ENV in ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS
        assert AGENT_DELEGATION_ENV == DELEGATION_ENV
        assert pn.AGENT_DELEGATION_ENV == DELEGATION_ENV


class TestFingerprint:
    def test_delegation_possibility_enters_fingerprint(self, tmp_path: Path) -> None:
        from test_session_prompt_fingerprint import Test_fingerprint_stability

        helper = Test_fingerprint_stability()
        composer, _prompts, app = helper._composer(tmp_path)
        kwargs = {"channel_mode": "default", "turn_tier": "owner"}
        off = helper._ctx(helper.OWNER, **kwargs)
        on = helper._ctx(helper.OWNER, delegation=True, **kwargs)
        assert composer.instruction_fingerprint(off) != composer.instruction_fingerprint(on)
        assert composer.instruction_fingerprint(on) == composer.instruction_fingerprint(
            helper._ctx(helper.OWNER, delegation=True, thread_ts="9.9", prompt="다른 요청", **kwargs))
        app.close()


class TestEngineHasSubagents:
    def test_follows_whether_profile_agents_exist(self) -> None:
        from types import SimpleNamespace

        from slack_cli_agent.engine.base import Engine

        table: dict[str, int] = {}
        fake = SimpleNamespace(agent_table=lambda: table)
        assert Engine.has_subagents(fake) is False  # type: ignore[arg-type]
        table["lookup"] = 1
        assert Engine.has_subagents(fake) is True  # type: ignore[arg-type]


class TestSyncTasksEnv:
    def test_claude_turn_turns_off_background_job(self) -> None:
        from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy

        env = ClaudeEnvironmentPolicy("shinji").build({"PATH": "/bin", "HOME": "/tmp"})
        assert env.get("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS") == "1"

    def test_overwrites_even_if_parent_environment_is_0(self) -> None:
        from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy

        env = ClaudeEnvironmentPolicy("shinji").build(
            {"PATH": "/bin", "HOME": "/tmp", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "0"})
        assert env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
