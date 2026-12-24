"""The single-loop turn: the main runs lookups itself, writes and every other guard stay as they were."""

from __future__ import annotations

import importlib
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.agent_definition import AgentDefinition
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.pipeline_env import EngineEnvMixin
from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.guard import hookkit, main_direct
from slack_cli_agent.guard.pretool import delegation_guard, dispatch, main_direct_guard, plan_gate
from slack_cli_agent.prompt import flow_sections
from slack_cli_agent.prompt.flow_sections import FlowSection
from slack_cli_agent.prompt.library import PromptLibrary
from slack_cli_agent.prompt.sections import CompositionContext, ParallelToolCallsSection, TurnTierSection

WORKERS = {
    "lookup": AgentDefinition(name="lookup", description="d", prompt="p", tools=("Read", "Grep", "Glob", "WebFetch")),
    "handoff": AgentDefinition(name="handoff", description="d", prompt="p", tools=("Read", "Bash", "Write")),
}
TOOLS = ToolSelection.from_names(
    ("Agent", "Read", "Grep", "Bash", "Write", "Skill", "mcp__jira__jira_search", "mcp__jira__jira_create_issue"),
)


def _env(tier: str, enabled: bool = True) -> dict[str, str]:
    stage: Any = SimpleNamespace(
        _main_direct_reads=enabled, _can_delegate=lambda tools: tools.can_delegate, _workers=lambda: WORKERS,
    )
    return EngineEnvMixin._delegation_env(stage, TOOLS, tier)


def _verdict(tool: str, env: dict[str, str], tool_input: dict[str, str]) -> hookkit.GuardResult | None:
    return main_direct_guard.check(hookkit.Call({"tool_name": tool, "tool_input": tool_input}, env))


LOOKUPS = [
    ("Read", {"file_path": "/repo/a.py"}),
    ("Grep", {"pattern": "x"}),
    ("Skill", {"skill": "slack-read"}),
    ("ToolSearch", {"query": "select:x"}),
    ("mcp__jira__jira_search", {"jql": "x"}),
    ("Bash", {"command": "gh issue list --state open; gh pr list"}),
    ("Bash", {"command": "python3 /skills/slack_read.py history C1 2>/dev/null | head -50"}),
]
WRITES = [
    ("Write", {"file_path": "/repo/a.py", "content": "x"}),
    ("mcp__jira__jira_create_issue", {"summary": "x"}),
    ("Bash", {"command": "git push origin main"}),
    ("Bash", {"command": "echo x > /repo/a.py"}),
    ("Bash", {"command": "gh pr merge 1 --rebase"}),
    ("Bash", {"command": "gh api repos/o/r/issues -f title=x"}),
    ("Bash", {"command": "curl -d x=1 https://example.com"}),
    ("Bash", {"command": "rm -rf /repo/a"}),
]


class TestGuard:
    @pytest.mark.parametrize(("tool", "tool_input"), LOOKUPS)
    def test_a_lookup_runs_only_when_on(self, tool: str, tool_input: dict[str, str]) -> None:
        assert _verdict(tool, _env("owner"), tool_input) is None
        denied = _verdict(tool, _env("owner", enabled=False), tool_input)
        assert denied is not None and "도구를 직접 부르지 않는다" in denied.deny

    @pytest.mark.parametrize(("tool", "tool_input"), WRITES)
    def test_a_write_still_goes_to_a_worker(self, tool: str, tool_input: dict[str, str]) -> None:
        denied = _verdict(tool, _env("owner"), tool_input)
        assert denied is not None and "조회뿐" in denied.deny
        assert "도구를 직접 부르지 않는다" not in denied.deny

    def test_a_tool_no_worker_holds_stays_closed(self) -> None:
        assert _verdict("WebSearch", _env("owner"), {"query": "x"}) is not None

    @pytest.mark.parametrize("tier", ["operator_full", "operator", "read", "readonly"])
    def test_other_senders_keep_the_old_env(self, tier: str) -> None:
        assert _env(tier) == _env(tier, enabled=False) == {"AGENT_DELEGATION": "lookup,handoff"}

    @pytest.mark.parametrize("tier", sorted(main_direct.TIERS))
    def test_owner_and_delegated_turns_open_it(self, tier: str) -> None:
        assert main_direct.enabled(_env(tier))

    @pytest.mark.parametrize("guard", [
        "restart_guard", "profile_edit_guard", "payment_secret_guard", "credential_read_guard", "install_guard",
        "commit_bypass_guard", "vault_write_guard",
    ])
    def test_a_later_guard_judges_a_main_call_like_a_worker_call(self, guard: str) -> None:
        modules = {name: module for name, module, _ in dispatch.ORDER}
        names = list(modules)
        assert names.index(guard) > names.index("main_direct_guard")
        source = importlib.import_module(modules[guard]).__file__
        assert source is not None and "agent_id" not in Path(source).read_text(encoding="utf-8")


def _ctx(tier: str, **kwargs: Any) -> CompositionContext:
    return CompositionContext(
        principal=Principal(user_id="U1", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False),
        turn_tier=tier, delegation=True, library=PromptLibrary(Path("/no-overrides")), **kwargs,
    )


class TestPrompt:
    def test_on_the_text_has_no_agent_only_rule(self) -> None:
        ctx = _ctx("owner", turn_acting_tools=("Write", "Bash"))
        text = FlowSection(main_direct=True).render(ctx) + TurnTierSection(True).render(ctx)
        assert "한 응답에 도구 호출 셋 이상" in text and 'subagent_type="lookup"' in text
        for old in ("Agent 만 부른다", "도구를 직접 부르지 않는다", "조회 1회로 끝나는 요청도", "조회를 맡겨 답한다"):
            assert old not in text

    @pytest.mark.parametrize("tier", ["operator_full", "operator"])
    def test_other_senders_read_the_same_text(self, tier: str) -> None:
        ctx = _ctx(tier)
        assert FlowSection(main_direct=True).render(ctx) == FlowSection().render(ctx)
        assert TurnTierSection(True).render(ctx) == TurnTierSection().render(ctx)

    def test_a_read_only_turn_keeps_writes_outside_permission(self) -> None:
        assert "외부 쓰기는 이 턴 권한 밖이다" in TurnTierSection(True).render(_ctx("owner", turn_reads_only=True))


def test_the_plan_names_no_worker_and_the_delegation_guard_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transcript = str(tmp_path / "s.jsonl")
    Path(transcript).write_text("", encoding="utf-8")
    branch = {"goal": "g", "source": "gh", "returns": "r", "delegate": "analyst", "depends_on": []}
    plan = {"status": "ok", "type": "branch", "branches": [branch, branch], "finished_at": time.time()}
    path = plan_gate.plan_path(transcript)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan), encoding="utf-8")
    monkeypatch.setenv("PLAN_GATE", "3")
    for name, value in _env("owner").items():
        monkeypatch.setenv(name, value)
    verdict, text = plan_gate.decide({"transcript_path": transcript, "tool_name": "Read"})
    assert verdict == "inject" and "Agent(" not in text and "위임" not in text
    data = {"tool_name": "Read", "tool_input": {"file_path": "/a"}, "transcript_path": transcript}
    assert delegation_guard.decide(data)[0] == "single_loop"


def test_on_by_default() -> None:
    assert RuntimeSettings().main_direct_reads is True


def test_slack_read_schemas_are_loaded_up_front_only_on_a_single_loop_turn() -> None:
    entries = {"slack_readonly": {"command": "python3"}, "jira": {"command": "jira"}}
    assert main_direct.preload_schemas(entries, _env("owner")) == {
        "slack_readonly": {"command": "python3", "alwaysLoad": True}, "jira": {"command": "jira"},
    }
    assert main_direct.preload_schemas(entries, _env("owner", enabled=False)) == entries


class TestLeanTurn:
    """A single-loop turn with no planner states the batching rule once, in the flow note."""

    def test_the_parallel_note_is_left_out_and_the_flow_note_says_it_short(self) -> None:
        ctx = _ctx("owner")
        assert ParallelToolCallsSection(True).applies_to(ctx) is False
        text = FlowSection(main_direct=True).render(ctx)
        assert flow_sections.FLOW_MAIN_DIRECT_LINES_LEAN in text
        assert flow_sections.FLOW_MAIN_DIRECT_LINES not in text

    @pytest.mark.parametrize(("main_direct_on", "tier", "kwargs"), [
        (True, "owner", {"plan_agent": True}),
        (False, "owner", {}),  # what the wiring passes when plan_flow is off
        (True, "operator", {}),
        (True, "owner", {"watch_check": True}),
    ])
    def test_other_turns_keep_the_parallel_note(
        self, main_direct_on: bool, tier: str, kwargs: dict[str, Any],
    ) -> None:
        assert ParallelToolCallsSection(main_direct_on).applies_to(_ctx(tier, **kwargs)) is True

    def test_a_turn_with_a_planner_keeps_the_full_lines(self) -> None:
        text = FlowSection(main_direct=True).render(_ctx("owner", plan_agent=True))
        assert flow_sections.FLOW_MAIN_DIRECT_LINES in text

    @pytest.mark.parametrize("lean", [True, False])
    def test_single_loop_lines_picks_the_variant(self, lean: bool) -> None:
        expected = flow_sections.FLOW_MAIN_DIRECT_LINES_LEAN if lean else flow_sections.FLOW_MAIN_DIRECT_LINES
        assert flow_sections.single_loop_lines("", lean=lean) == expected
