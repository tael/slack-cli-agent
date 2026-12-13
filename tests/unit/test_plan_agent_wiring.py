"""Planner subagent wiring: switch, env, and the per-turn --agents entry."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_engine_agents import LOOKUP, OWNER_TOOLS, _agents_arg, _profile, _request

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.guard import plan_agent as pa
from slack_cli_agent.guard import plan_start as ps


def _env(**extra: str) -> dict[str, str]:
    return {"PLAN_GATE": "3", "AGENT_DELEGATION": "lookup,analyst", pa.PLAN_AGENT_ENV: "1", **extra}


def _cmd(tmp_path: Path, tools: ToolSelection, env: dict[str, str]) -> list[str]:
    engine = ClaudeEngine(_profile(agents={"lookup": LOOKUP}), RuntimeSettings())
    request = _request(tmp_path, tools)
    request = type(request)(**{**request.__dict__, "engine_env": env})
    return engine.build_command(request)


class TestSettingAndAllowlist:
    def test_default_off_and_allowlisted(self) -> None:
        assert RuntimeSettings().plan_agent is False
        assert pa.PLAN_AGENT_ENV in ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS


class TestPipelineEnv:
    def _pipeline(self, tmp_path: Path, agent: bool, delegates: bool) -> Any:
        from test_pipeline import build_pipeline, ok_response

        pipeline, _ = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline._plan_gate_responses = 3
        pipeline._plan_agent = agent
        pipeline._can_delegate = lambda tools: delegates
        return pipeline

    @pytest.mark.parametrize(
        ("agent", "delegates", "expected"),
        [(True, True, True), (False, True, False), (True, False, False)],
    )
    def test_set_only_when_switch_on_and_turn_delegates(
        self, tmp_path: Path, agent: bool, delegates: bool, expected: bool,
    ) -> None:
        pipeline = self._pipeline(tmp_path, agent, delegates)
        env = pipeline._plan_gate_env("owner", None, OWNER_TOOLS)
        assert (env.get(pa.PLAN_AGENT_ENV) == "1") is expected
        assert env["PLAN_GATE"] == "3"

    def test_not_set_when_plan_gate_is_off(self, tmp_path: Path) -> None:
        pipeline = self._pipeline(tmp_path, True, True)
        pipeline._plan_gate_responses = 0
        assert pipeline._plan_gate_env("owner", None, OWNER_TOOLS) == {}

    def test_not_set_without_a_tool_list(self, tmp_path: Path) -> None:
        pipeline = self._pipeline(tmp_path, True, True)
        assert pa.PLAN_AGENT_ENV not in pipeline._plan_gate_env("owner", None)


class TestAgentsArgument:
    def test_planner_entry_only_with_env_on(self, tmp_path: Path) -> None:
        on = _agents_arg(_cmd(tmp_path, OWNER_TOOLS, _env()))
        off = _agents_arg(_cmd(tmp_path, OWNER_TOOLS, {"PLAN_GATE": "3"}))
        assert on is not None and off is not None
        planner = on["planner"]
        assert planner["model"] == "haiku" and planner["tools"] == []
        assert planner["prompt"] == pa.agent_prompt(True, env=_env())
        assert planner["description"]
        assert "planner" not in off
        assert {k: v for k, v in on.items() if k != "planner"} == off

    def test_prompt_follows_the_turn_env(self, tmp_path: Path) -> None:
        env = _env(**{
            ps.WORKFLOWS_ENV: json.dumps({"deep": "깊은 조사"}), ps.INTAKE_ENV: "1",
            ps.INTAKE_SCHEMA_ENV: "2", ps.SOURCES_ENV: json.dumps(["Read", "Grep"]),
            ps.REFINE_ENV: "combined",
        })
        sent = _agents_arg(_cmd(tmp_path, OWNER_TOOLS, env))
        assert sent is not None
        assert sent["planner"]["prompt"] == pa.agent_prompt(
            True, {"deep": "깊은 조사"}, True, ["Read", "Grep"], "combined", 2, "", env,
        )

    def test_steps_section_is_part_of_the_prompt(self, tmp_path: Path) -> None:
        env = _env(**{ps.STEPS_ENV: "1", ps.SKILLS_ENV: json.dumps([{"name": "s1", "description": "d"}])})
        sent = _agents_arg(_cmd(tmp_path, OWNER_TOOLS, env))
        assert sent is not None and "[단계 계획]" in sent["planner"]["prompt"] and "s1" in sent["planner"]["prompt"]

    def test_no_planner_where_no_agents_are_sent(self, tmp_path: Path) -> None:
        cmd = _cmd(tmp_path, ToolSelection.allow(["Read"]), _env())
        assert _agents_arg(cmd) is None

    def test_worker_names_unchanged(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(_profile(agents={"lookup": LOOKUP}), RuntimeSettings())
        assert "planner" not in engine.agent_table()
        assert engine.has_subagents()

    def test_delegate_line_lists_only_the_turn_workers(self) -> None:
        prompt = pa.planner_entry(_env())["prompt"]
        assert ps.delegate_line(("lookup", "analyst")) in prompt
        assert ps.delegate_line(ps.WORKERS) not in prompt
