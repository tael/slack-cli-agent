"""The single-loop turn: the main calls what its workers hold; the cap and every later guard still judge it."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.agent_definition import AgentDefinition
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.pipeline_deps import PlanOptions, ProfileFacts
from slack_cli_agent.core.pipeline_flow import TurnFlow
from slack_cli_agent.engine.environment import CURL_HOME_DIR
from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.guard import hookkit, main_direct
from slack_cli_agent.guard.pretool import agent_cap, dispatch, main_direct_guard
from slack_cli_agent.prompt.flow_sections import FlowSection
from slack_cli_agent.prompt.library import PromptLibrary
from slack_cli_agent.prompt.sections import CompositionContext, TurnTierSection

WORKERS = {
    "lookup": AgentDefinition(name="lookup", description="d", prompt="p", tools=("Read", "Grep", "Glob", "WebFetch")),
    "handoff": AgentDefinition(name="handoff", description="d", prompt="p", tools=("Read", "Bash", "Write")),
}
TOOLS = ToolSelection.from_names(
    ("Agent", "Read", "Grep", "Bash", "Write", "Skill", "mcp__jira__jira_search", "mcp__jira__jira_create_issue"),
)


def _env(tier: str, enabled: bool = True) -> dict[str, str]:
    engine: Any = SimpleNamespace(has_subagents=lambda: True, agent_table=lambda: WORKERS)
    flow = TurnFlow(engine, ProfileFacts(default_workdir=Path()), PlanOptions(main_direct_reads=enabled), None)
    return flow.delegation_env(TOOLS, tier)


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
    @pytest.mark.parametrize(("tool", "tool_input"), LOOKUPS + WRITES)
    def test_the_main_calls_what_a_worker_holds_only_when_on(self, tool: str, tool_input: dict[str, str]) -> None:
        assert _verdict(tool, _env("owner"), tool_input) is None
        denied = _verdict(tool, _env("owner", enabled=False), tool_input)
        assert denied is not None and "도구를 직접 부르지 않는다" in denied.deny

    @pytest.mark.parametrize("tool", ["WebSearch", "Edit", "mcp__jira__jira_delete_issue"])
    def test_a_tool_no_worker_holds_stays_closed(self, tool: str) -> None:
        denied = _verdict(tool, _env("owner"), {"query": "x"})
        assert denied is not None and "이 턴의 작업자에게 없어" in denied.deny
        assert "조회뿐" not in denied.deny

    @pytest.mark.parametrize(("tool", "tool_input"), [WRITES[0], WRITES[2], LOOKUPS[0]])
    def test_over_the_cap_nothing_runs(self, tmp_path: Path, tool: str, tool_input: dict[str, str]) -> None:
        path = tmp_path / "s.jsonl"
        usage = {"input_tokens": agent_cap.DEEP_CAPS.main_tokens + 1}
        rows = [
            {"type": "user", "message": {"role": "user", "content": "고쳐 줘"}},
            {"type": "assistant", "message": {"id": "m1", "usage": usage, "content": []}},
        ]
        path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        data = {"tool_name": tool, "tool_input": tool_input, "transcript_path": str(path), "tool_use_id": "t1"}
        denied = main_direct_guard.check(hookkit.Call(data, _env("owner")))
        assert denied is not None and "도구와 작업자 호출을 더 할 수 없다" in denied.deny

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


@pytest.mark.parametrize(("guard", "tool", "tool_input"), [
    (None, "Bash", {"command": "echo x > notes.txt"}),
    ("commit_bypass_guard", "Bash", {"command": "git commit --no-verify -m x"}),
    ("credential_read_guard", "Read", {"file_path": "/state/credentials.json"}),
    ("restart_guard", "Bash", {"command": "launchctl kickstart -k gui/501/local.bot"}),
])
def test_later_guards_still_judge_the_main_through_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, guard: str | None, tool: str, tool_input: dict[str, str],
) -> None:
    monkeypatch.setenv("RESTART_GUARD_LABELS", "local.bot")
    env = {**_env("owner"), "SCA_STATE_DIR": str(tmp_path / "state")}
    data = {"tool_name": tool, "tool_input": tool_input, "session_id": "s1", "tool_use_id": "t1"}
    reply = hookkit.run_guards(dispatch.guards(), hookkit.Call(data, env)) or {}
    output = reply.get("hookSpecificOutput", {})
    if guard is None:
        assert "permissionDecision" not in output
    else:
        assert output["permissionDecision"] == "deny"
        assert f"[가드: {guard}]" in output["permissionDecisionReason"]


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

    @pytest.mark.parametrize("names", [(), ("Write", "Bash")])
    def test_on_the_text_lets_the_main_write_and_run(self, names: tuple[str, ...]) -> None:
        ctx = _ctx("owner", turn_acting_tools=names)
        text = FlowSection(main_direct=True).render(ctx) + TurnTierSection(True).render(ctx)
        assert "명령 몇 번으로 끝나는 쓰기와 실행도 메인이 직접" in text
        worker_only = ("쓰기와 실행은 맞는 작업자", "커밋·푸시처럼 실행이 필요한 일", "끝나는 조회는 맡기지")
        for old in worker_only:
            assert old not in text

    def test_on_the_text_keeps_a_slow_command_out_of_a_worker_batch(self) -> None:
        text = FlowSection(main_direct=True).render(_ctx("owner"))
        assert "앞 호출이 끝나야 시작한다" in text and "오래 걸리는 명령은 작업자에게 맡겨" in text

    def test_on_the_text_states_the_time_cap_and_splits_long_writes(self) -> None:
        text = FlowSection(main_direct=True).render(_ctx("owner"))
        assert f"{agent_cap.DEEP_CAPS.elapsed_sec}초" in text and "나눠" in text

    def test_on_the_text_gives_a_remote_download_the_limits_of_the_bundled_curl_config(self) -> None:
        text = FlowSection(main_direct=True).render(_ctx("owner"))
        limits = (CURL_HOME_DIR / ".curlrc").read_text().splitlines()
        assert limits
        for limit in limits:
            assert "--" + limit.replace(" = ", " ") in text

    def test_on_the_text_sends_a_command_of_unknown_length_to_the_background_block(self) -> None:
        text = FlowSection(main_direct=True).render(_ctx("owner"))
        assert "전경에서 기다리지 않는다" in text and "백그라운드 명령 블록" in text
        assert "모델을 실제로 호출하는 시험" in text

    def test_on_the_text_keeps_file_content_out_of_the_command_line(self) -> None:
        text = FlowSection(main_direct=True).render(_ctx("owner"))
        assert "heredoc 에 담지 않고 Write 로" in text

    @pytest.mark.parametrize("tier", ["operator_full", "operator"])
    def test_other_senders_read_the_same_text(self, tier: str) -> None:
        ctx = _ctx(tier)
        assert FlowSection(main_direct=True).render(ctx) == FlowSection().render(ctx)
        assert TurnTierSection(True).render(ctx) == TurnTierSection().render(ctx)

    def test_a_read_only_turn_keeps_writes_outside_permission(self) -> None:
        assert "외부 쓰기는 이 턴 권한 밖이다" in TurnTierSection(True).render(_ctx("owner", turn_reads_only=True))


def test_on_by_default() -> None:
    assert RuntimeSettings().main_direct_reads is True


def test_slack_read_schemas_are_loaded_up_front_only_on_a_single_loop_turn() -> None:
    entries = {"slack_readonly": {"command": "python3"}, "jira": {"command": "jira"}}
    assert main_direct.preload_schemas(entries, _env("owner")) == {
        "slack_readonly": {"command": "python3", "alwaysLoad": True}, "jira": {"command": "jira"},
    }
    assert main_direct.preload_schemas(entries, _env("owner", enabled=False)) == entries
