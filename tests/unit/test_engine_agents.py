"""Profile agents key and the claude --agents argument.

A worker's tools are the intersection of its definition tools and the turn's
--tools; without Agent in the turn, a passed definition cannot be called.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.config.profile import AgentDefinition, Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.base import EngineRequest
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.guard.finish_review import ToolCall, _is_advisor_call
from slack_cli_agent.guard.pretool.worker_wait_cap import WORKER_WAIT_SEC

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "profiles" / "example.example.json"

LOOKUP = {
    "description": "조회 전용 작업자",
    "model": "haiku",
    "tools": ["Read", "Grep", "Glob", "mcp__probe__echo"],
    "prompt": "조회만 한다",
}


def _profile(engine_type: str = "claude", **extra: Any) -> Profile:
    return Profile.from_dict({
        "name": "bot",
        "primary_engine": {"type": engine_type, "binary": f"/usr/bin/{engine_type}", "model": "m"},
        "owner_user_id": "U-OWNER",
        "troubleshoot_channel": "C-T",
        **extra,
    })


def _request(tmp_path: Path, tools: ToolSelection) -> EngineRequest:
    return EngineRequest(
        prompt="p",
        system_prompt="s",
        session_id="11111111-1111-1111-1111-111111111111",
        resume=False,
        model="m",
        effort="medium",
        workdir=tmp_path,
        tools=tools,
    )


def _agents_arg(cmd: list[str]) -> dict[str, Any] | None:
    if "--agents" not in cmd:
        return None
    return json.loads(cmd[cmd.index("--agents") + 1])


OWNER_TOOLS = ToolSelection.allow(["Read", "Grep", "Glob", "Bash", "Agent", "mcp__probe__*"])
BASE_TOOLS = ToolSelection.allow(["Read", "Grep", "Glob"])


class TestProfileParsing:
    def test_no_key_gives_empty_dict(self) -> None:
        assert dict(_profile().agents) == {}

    def test_reads_inline_definition(self) -> None:
        agents = _profile(agents={"lookup": LOOKUP}).agents
        d = agents["lookup"]
        assert (d.name, d.model, d.tools, d.prompt) == (
            "lookup", "haiku", ("Read", "Grep", "Glob", "mcp__probe__echo"), "조회만 한다"
        )

    def test_omitting_tools_gives_none(self) -> None:
        d = AgentDefinition.from_dict("x", {"description": "d", "prompt": "p"})
        assert d.tools is None
        assert "tools" not in d.cli_entry()
        assert "model" not in d.cli_entry()

    @pytest.mark.parametrize(
        "name, data, needle",
        [
            ("Lookup", LOOKUP, "이름"),
            ("lookup", {**LOOKUP, "description": ""}, "description"),
            ("lookup", {"description": "d"}, "prompt"),
            ("lookup", {"description": "d", "prompt": "p", "prompt_file": "a.md"}, "prompt"),
            ("lookup", {**LOOKUP, "tools": []}, "tools"),
            ("lookup", {**LOOKUP, "tools": "Read"}, "tools"),
            ("lookup", {**LOOKUP, "tools": ["Read", ""]}, "tools"),
            ("lookup", {**LOOKUP, "model": 3}, "model"),
            ("lookup", "문자열", "객체"),
        ],
    )
    def test_rejects_invalid_definition(self, name: str, data: Any, needle: str) -> None:
        with pytest.raises(ConfigError, match=needle):
            _profile(agents={name: data})

    def test_non_object_agents_rejected(self) -> None:
        with pytest.raises(ConfigError, match="agents"):
            _profile(agents=["lookup"])

    def test_reads_relative_prompt_file_relative_to_profile_file(self, tmp_path: Path) -> None:
        (tmp_path / "agents").mkdir()
        (tmp_path / "agents" / "lookup.md").write_text("파일 지시문\n", encoding="utf-8")
        data = {
            "name": "bot",
            "primary_engine": {"type": "claude", "binary": "/usr/bin/claude", "model": "m"},
            "agents": {"lookup": {"description": "d", "prompt_file": "agents/lookup.md"}},
        }
        (tmp_path / "bot.json").write_text(json.dumps(data), encoding="utf-8")
        d = Profile.load("bot", [tmp_path]).agents["lookup"]
        assert d.prompt == "파일 지시문"
        assert d.prompt_file == tmp_path / "agents" / "lookup.md"

    def test_missing_prompt_file_is_rejected_with_the_file_name(self, tmp_path: Path) -> None:
        data = {
            "name": "bot",
            "primary_engine": {"type": "claude", "binary": "/usr/bin/claude", "model": "m"},
            "agents": {"lookup": {"description": "d", "prompt_file": "agents/none.md"}},
        }
        (tmp_path / "bot.json").write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(ConfigError, match=r"bot\.json"):
            Profile.load("bot", [tmp_path])

    def test_an_absolute_prompt_file_is_read_directly(self, tmp_path: Path) -> None:
        f = tmp_path / "v.md"
        f.write_text("검증", encoding="utf-8")
        d = _profile(agents={"v": {"description": "d", "prompt_file": str(f)}}).agents["v"]
        assert d.prompt == "검증"

    def test_does_not_make_argument_from_unread_relative_file(self) -> None:
        d = _profile(agents={"v": {"description": "d", "prompt_file": "agents/v.md"}}).agents["v"]
        with pytest.raises(ConfigError, match="읽히지"):
            d.cli_entry()


DEFAULT_WORKERS = (
    "lookup", "analyst", "executor", "handoff", "coder", "vault", "probe", "verifier", "writer", "slack", "advisor",
)


class TestArgumentGeneration:
    def test_passed_only_on_turn_with_agent_opened(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(_profile(agents={"lookup": LOOKUP}), RuntimeSettings())
        cmd = engine.build_command(_request(tmp_path, OWNER_TOOLS))
        sent = _agents_arg(cmd)
        assert sent is not None
        # The profile's own entry wins over the core default of the same name.
        assert sent["lookup"] == {
            "description": "조회 전용 작업자",
            "prompt": "조회만 한다",
            "model": "haiku",
            "tools": ["Read", "Grep", "Glob", "mcp__probe__echo"],
        }
        assert set(sent) == set(DEFAULT_WORKERS)

    def test_old_name_task_is_also_seen_as_agent(self, tmp_path: Path) -> None:
        engine = ClaudeEngine(_profile(agents={"lookup": LOOKUP}), RuntimeSettings())
        cmd = engine.build_command(_request(tmp_path, ToolSelection.allow(["Read", "Task"])))
        assert _agents_arg(cmd) is not None

    @pytest.mark.parametrize(
        "tools",
        [BASE_TOOLS, ToolSelection.unrestricted(), ToolSelection.forbid_all()],
        ids=["base_tools", "unrestricted", "forbidden"],
    )
    def test_not_passed_on_turn_without_agent(self, tmp_path: Path, tools: ToolSelection) -> None:
        engine = ClaudeEngine(_profile(agents={"lookup": LOOKUP}), RuntimeSettings())
        assert "--agents" not in engine.build_command(_request(tmp_path, tools))

    def test_profile_without_agents_leaves_command_unchanged(self, tmp_path: Path) -> None:
        plain = ClaudeEngine(_profile(agents=False), RuntimeSettings())
        with_agents = ClaudeEngine(_profile(agents={"lookup": LOOKUP}), RuntimeSettings())
        req = _request(tmp_path, OWNER_TOOLS)
        cmd = plain.build_command(req)
        assert "--agents" not in cmd
        other = with_agents.build_command(req)
        i = other.index("--agents")
        assert other[:i] + other[i + 2:] == cmd

    def test_the_tool_axis_verdict_is_unrelated_to_agents(self, tmp_path: Path) -> None:
        plain = ClaudeEngine(_profile(), RuntimeSettings())
        with_agents = ClaudeEngine(_profile(agents={"lookup": LOOKUP}), RuntimeSettings())
        req = _request(tmp_path, OWNER_TOOLS)
        assert plain.capabilities_for(req) == with_agents.capabilities_for(req)

    def test_codex_engine_does_not_use_agents(self, tmp_path: Path) -> None:
        engine = CodexEngine(_profile("codex", agents={"lookup": LOOKUP}), RuntimeSettings())
        cmd = " ".join(engine.build_command(_request(tmp_path, OWNER_TOOLS)))
        assert "--agents" not in cmd
        assert "조회만 한다" not in cmd


#: Definitions whose return format is a lookup answer. The ones left over
#: report what they changed instead, so they are checked separately.
LOOKUP_AGENTS = frozenset({"lookup", "analyst", "verifier"})


class TestDeploymentDefinition:
    def test_sample_definition_is_read_from_file(self) -> None:
        profile = Profile._read(EXAMPLE)
        assert set(profile.agents) == LOOKUP_AGENTS | {"probe", "coder", "vault", "writer", "slack", "handoff"}
        for d in profile.agents.values():
            assert d.prompt and d.tools
            # Korean runs about one token per character, so the cap is in characters.
            assert len(d.prompt) < 2500, (d.name, len(d.prompt))
            # Every definition caps its own run, or a stuck branch holds the turn.
            assert "회 이내" in d.prompt and re.search(r"[분초] 이내", d.prompt), d.name
            assert "다른 작업자를 부르지 않는다" in d.prompt, d.name
            assert "Agent" not in d.tools and "Task" not in d.tools

    def test_the_lookup_definition_returns_the_conclusion_and_supporting_figures(self) -> None:
        agents = Profile._read(EXAMPLE).agents
        for name in sorted(LOOKUP_AGENTS):
            prompt = agents[name].prompt
            assert len(prompt) < 1500, (name, len(prompt))
            assert "15회" in prompt and f"{WORKER_WAIT_SEC}초" in prompt
            for label in ("결론", "근거 수치", "실패한 조회"):
                assert label in prompt, (name, label)

    def test_job_definition_returns_what_was_done_and_remaining_job(self) -> None:
        agents = Profile._read(EXAMPLE).agents
        for name in ("probe", "coder", "vault"):
            prompt = agents[name].prompt
            assert "남은 작업" in prompt or "확인 범위" in prompt, name
            assert "외부에 글을 남기" in prompt, name

    def test_job_definition_does_not_commit_or_restart(self) -> None:
        agents = Profile._read(EXAMPLE).agents
        assert "git commit" in agents["coder"].prompt and "git push" in agents["coder"].prompt
        assert "재기동하지 않는다" in agents["probe"].prompt

    def test_the_read_only_definition_has_no_bash_and_no_writing_tools(self) -> None:
        # A scoped entry like Bash(git:*) still opens all of Bash, so read-only definitions omit Bash.
        agents = Profile._read(EXAMPLE).agents
        for name in ("lookup", "verifier"):
            tools = agents[name].tools or ()
            assert not any(t.split("(")[0] in {"Bash", "Write", "Edit", "NotebookEdit"} for t in tools)
        for d in agents.values():
            assert not any(t.endswith("__*") for t in d.tools or ()), d.name

    def test_the_model_is_not_an_advisor(self) -> None:
        for d in Profile._read(EXAMPLE).agents.values():
            assert "fable" not in d.model

    def test_worker_call_is_not_counted_as_advisor_call(self) -> None:
        call = ToolCall(name="Agent", input={"subagent_type": "lookup", "prompt": "p"})
        assert _is_advisor_call(call, "fable") is False


class TestWorkerSkillFollowsTurn:
    """A worker gets Skill only when the turn itself has it, so a channel with
    skills off keeps its workers without skills too."""

    @pytest.mark.parametrize("grant", ["Skill", "Skill(slack-read)"], ids=["all_skills", "scoped_skill"])
    def test_worker_gets_skill_when_turn_has_it(self, tmp_path: Path, grant: str) -> None:
        tools = ToolSelection.allow(["Read", "Grep", "Glob", "Bash", "Agent", grant])
        sent = _agents_arg(ClaudeEngine(_profile(), RuntimeSettings()).build_command(_request(tmp_path, tools)))
        assert sent is not None
        for name in ("lookup", "analyst", "executor", "probe", "slack"):
            assert "Skill" in sent[name]["tools"], name

    def test_worker_has_no_skill_when_turn_lacks_it(self, tmp_path: Path) -> None:
        sent = _agents_arg(ClaudeEngine(_profile(), RuntimeSettings()).build_command(_request(tmp_path, OWNER_TOOLS)))
        assert sent is not None
        assert all("Skill" not in entry.get("tools", ()) for entry in sent.values())

    def test_worker_without_tool_list_is_left_unrestricted(self, tmp_path: Path) -> None:
        open_worker = {"description": "d", "prompt": "p"}
        tools = ToolSelection.allow(["Read", "Agent", "Skill"])
        engine = ClaudeEngine(_profile(agents={"open": open_worker}), RuntimeSettings())
        sent = _agents_arg(engine.build_command(_request(tmp_path, tools)))
        assert sent is not None
        assert "tools" not in sent["open"]


class TestHandoffCoversWhatTheMainLost:
    """The main calls no tool itself on a delegating turn, so handoff carries
    the web tools and the turn's MCP tools for work no other worker fits."""

    def test_handoff_has_web_tools(self, tmp_path: Path) -> None:
        sent = _agents_arg(ClaudeEngine(_profile(), RuntimeSettings()).build_command(_request(tmp_path, OWNER_TOOLS)))
        assert sent is not None
        assert {"WebSearch", "WebFetch"} <= set(sent["handoff"]["tools"])

    def test_handoff_gets_the_turns_mcp_tools_and_others_do_not(self, tmp_path: Path) -> None:
        tools = ToolSelection.allow(["Read", "Bash", "Agent", "mcp__jira__jira_search", "mcp__snowflake"])
        sent = _agents_arg(ClaudeEngine(_profile(), RuntimeSettings()).build_command(_request(tmp_path, tools)))
        assert sent is not None
        assert {"mcp__jira__jira_search", "mcp__snowflake"} <= set(sent["handoff"]["tools"])
        for name in ("lookup", "executor"):
            assert not any(tool.startswith("mcp__") for tool in sent[name]["tools"]), name
