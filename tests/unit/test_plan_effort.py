"""The plan_effort profile setting reaches both the prestart and the serial planner."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_engine_agents import OWNER_TOOLS
from test_pipeline import build_pipeline, ok_response
from test_plan_agent_wiring import _env
from test_plan_prestart import _Host, _turn

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.pipeline_plan_prestart import PlanStageMixin
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.guard import plan_agent as pa


def _gate_env(tmp_path: Path, effort: str) -> dict[str, str]:
    pipeline, _ = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
    pipeline._plan_gate_responses = 3
    pipeline._can_delegate = lambda tools: True
    pipeline._plan_effort = effort
    env: dict[str, str] = pipeline._plan_gate_env("owner", None, OWNER_TOOLS)
    return env


def test_setting_defaults_to_unset() -> None:
    assert RuntimeSettings().plan_effort == ""


@pytest.mark.parametrize(("effort", "sent"), [("low", "low"), ("", None), ("fastest", None)])
def test_only_a_known_level_reaches_the_turn_env(tmp_path: Path, effort: str, sent: str | None) -> None:
    assert _gate_env(tmp_path, effort).get(pa.EFFORT_ENV) == sent


def test_the_env_name_passes_the_engine_allow_list() -> None:
    assert pa.EFFORT_ENV in ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS


def test_serial_planner_entry_carries_the_effort() -> None:
    assert pa.planner_entry(_env(**{pa.EFFORT_ENV: "low"}))["effort"] == "low"
    assert "effort" not in pa.planner_entry(_env())


@pytest.mark.parametrize("effort", ["low", ""])
def test_prestart_call_follows_the_turn_env(tmp_path: Path, effort: str) -> None:
    host = _Host()
    extra = {pa.EFFORT_ENV: effort} if effort else {}
    with host._plan_prestart_stage(_turn(tmp_path, _env(**extra))):
        pass
    assert host.launched[0]["effort"] == effort


@pytest.mark.parametrize("effort", ["low", ""])
def test_one_shot_command_passes_the_effort_only_when_given(effort: str) -> None:
    command = PlanStageMixin._oneshot_claude("p", model="haiku", env={}, effort=effort).command
    assert command.count("--effort") == bool(effort)
    if effort:
        assert command[command.index("--effort") + 1] == effort
