"""Integration cross-check of the plan flow.

A real pipeline EngineRequest goes to a ClaudeEngine with an agents profile.
- owner turn: --agents is passed, PLAN_GATE reaches the engine process env,
  and Agent stays in the audit row's tools_builtin
- base_tools turn: neither --agents nor PLAN_GATE
- workers named by FLOW_NOTE exist in the sample profile
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from slack_cli_agent.auth.tools import ToolPolicy
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.guard.delegation import AGENT_DELEGATION_ENV
from slack_cli_agent.guard.pretool.plan_gate import PLAN_GATE_ENV
from slack_cli_agent.prompt.library import PromptLibrary

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "profiles" / "example.example.json"

OWNER_TOOLS = ("Bash", "Agent", "mcp__snowflake__run_snowflake_query")


def _requests(tmp_path: Path) -> tuple[EngineRequest, EngineRequest]:
    from test_pipeline import build_pipeline, make_ctx, ok_response

    policy = ToolPolicy(base_tools=("Read", "Grep", "Glob"), owner_tools=OWNER_TOOLS)
    pipeline, deps = build_pipeline(
        responses=[ok_response(), ok_response()], tmp_path=tmp_path, tool_policy=policy,
    )
    pipeline._plan_gate_responses = RuntimeSettings().plan_gate_responses
    pipeline._engine.subagents = True
    pipeline.handle(make_ctx(channel="C1", user="UOWNER", ts="1700000001.000100",
                             thread_ts="1700000001.000100"))
    pipeline.handle(make_ctx(channel="C1", user="U2", ts="1700000002.000100",
                             thread_ts="1700000002.000100"))
    owner, base = deps["runner"].calls
    return owner, base


def _engine() -> ClaudeEngine:
    profile = Profile._read(EXAMPLE)
    assert set(profile.agents) >= {"lookup", "analyst"}
    return ClaudeEngine(profile, RuntimeSettings())


def _child_env(request: EngineRequest) -> dict[str, Any]:
    policy = ClaudeEnvironmentPolicy(profile_name="example", home_dir=None)
    return policy.build({"PATH": "/usr/bin", **request.engine_env})


def test_owner_turn_receives_agents_and_plan_gate_together(tmp_path: Path) -> None:
    owner, _ = _requests(tmp_path)
    assert "Agent" in owner.tools.names
    cmd = _engine().build_command(owner)
    assert "--agents" in cmd
    assert _child_env(owner).get(PLAN_GATE_ENV) == "3"


def test_base_tools_turn_receives_neither(tmp_path: Path) -> None:
    _, base = _requests(tmp_path)
    assert "Agent" not in base.tools.names
    cmd = _engine().build_command(base)
    assert "--agents" not in cmd
    assert PLAN_GATE_ENV not in base.engine_env
    assert PLAN_GATE_ENV not in _child_env(base)


def test_audit_row_leaves_agent_only_for_a_turn_where_agent_is_opened(tmp_path: Path) -> None:
    owner, base = _requests(tmp_path)
    engine = _engine()
    assert "Agent" in engine.footprint_for(owner).as_audit_dict()["tools_builtin"]
    assert "Agent" not in engine.footprint_for(base).as_audit_dict()["tools_builtin"]


def test_worker_called_by_flow_note_is_in_sample_definition() -> None:
    note = PromptLibrary(Path("/does/not/exist")).text("FLOW_DELEGATION_NOTE")
    named = set(re.findall(r'subagent_type="(\w+)"', note))
    assert named == {"lookup", "analyst", "probe", "coder", "vault", "writer", "verifier", "slack", "handoff"}
    assert named <= set(Profile._read(EXAMPLE).agents)
    for name in named:
        assert (REPO / "profiles" / "agents" / f"{name}.md").is_file()


def test_a_hook_rejection_phrase_left_in_the_transcript_counts_as_a_rejection() -> None:
    # claude records a PreToolUse denial in tool_result as "PreToolUse:<tool> hook error: <reason>";
    # without stripping that prefix denials count as zero and the retry allowance never applies.
    from slack_cli_agent.guard.pretool import serial_read_guard as srg

    def turn(reason: str, n: int) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = [{"type": "user", "message": {"content": "조사해 줘"}}]
        for i in range(n):
            records.append({"type": "assistant", "message": {"id": f"m{i}", "content": [
                {"type": "tool_use", "id": f"t{i}", "name": "Read", "input": {"file_path": "/x"}}]}})
            records.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"t{i}", "is_error": True,
                 "content": f"PreToolUse:Read hook error: {reason}"}]}})
        return records

    serial = srg.responses_since_prompt(turn(srg.MARKER + " x", 2))
    assert all(u.denied for r in serial for u in r.uses)


def _effective_workers(path: Path) -> set[str]:
    """Workers a primary-engine turn can call, advisor aside.

    Profiles may leave `agents` out and take the core defaults, so the raw
    `agents` field no longer lists what a turn gets.
    """
    from slack_cli_agent.config.agent_definition import ADVISOR_NAME

    profile = Profile._read(path)
    return set(profile.agents_for(profile.primary_engine, engine_takes_subagents=True)) - {ADVISOR_NAME}


def test_planner_workers_equals_profile_workers_and_flow_note() -> None:
    from slack_cli_agent.guard import plan_start

    note = PromptLibrary(Path("/does/not/exist")).text("FLOW_DELEGATION_NOTE")
    named = set(re.findall(r'subagent_type="(\w+)"', note))
    assert set(plan_start.WORKERS) == named
    shinji = REPO / "profiles" / "shinji.json"
    if shinji.exists():
        assert set(plan_start.WORKERS) <= _effective_workers(shinji)
    assert set(plan_start.WORKERS) == set(Profile._read(EXAMPLE).agents)
    for name in plan_start.WORKERS:
        assert name in plan_start._DELEGATE_WITH_WORKERS


def test_verifier_model_is_at_least_the_main_model() -> None:
    from slack_cli_agent.config.default_agents import default_agents

    assert default_agents()["verifier"].model == "opus"


def test_the_guidance_does_not_mention_a_worker_missing_from_the_profile() -> None:
    from slack_cli_agent.prompt.flow_sections import registered_lines

    note = PromptLibrary(Path("/does/not/exist")).text("FLOW_DELEGATION_NOTE")
    kept = registered_lines(note, ("lookup", "analyst"))
    assert set(re.findall(r'subagent_type="(\w+)"', kept)) == {"lookup", "analyst"}
    assert "위임 지시문은" in kept and "종료 기한" in kept
    assert registered_lines(note, tuple(plan_start_workers())) == note


def plan_start_workers() -> tuple[str, ...]:
    from slack_cli_agent.guard import plan_start
    return plan_start.WORKERS


def test_planner_only_lets_registered_workers_be_chosen() -> None:
    from slack_cli_agent.guard import plan_start

    env = {AGENT_DELEGATION_ENV: "lookup,analyst,executor"}
    assert plan_start.registered_workers(env) == ("lookup", "analyst")
    assert plan_start.registered_workers({AGENT_DELEGATION_ENV: "1"}) == plan_start.WORKERS
    line = plan_start.delegate_line(("lookup", "analyst"))
    assert "lookup" in line and "coder" not in line
    assert plan_start.delegate_line(plan_start.WORKERS) == plan_start._DELEGATE_WITH_WORKERS


def test_delegation_guideline_separates_diagnosis_from_fix_and_sets_end_deadline() -> None:
    note = PromptLibrary(Path("/does/not/exist")).text("FLOW_DELEGATION_NOTE")
    assert "진단과 수정을 한 작업자에게 함께 맡기지 않는다" in note
    assert "종료 기한" in note


def test_the_local_profile_registers_all_guideline_workers() -> None:
    """A local profile with agents (gitignored, so absent in CI) must
    register every worker the delegation note names, else the main is told
    about agents that do not exist (FlowSection still filters them)."""
    note = PromptLibrary(Path("/does/not/exist")).text("FLOW_DELEGATION_NOTE")
    named = set(re.findall(r'subagent_type="(\w+)"', note))
    for name in ("asuka", "shinji"):
        path = REPO / "profiles" / f"{name}.json"
        if not path.exists():
            continue
        agents = _effective_workers(path)
        assert named <= agents, (name, sorted(named - agents))
