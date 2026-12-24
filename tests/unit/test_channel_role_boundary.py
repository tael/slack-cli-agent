"""Non-owner role boundaries must not be wider than the reference implementation.

- operator gets only the profile's operator_tools, never server wildcards or browser tools
- a non-owner codex turn is read-only even in operator_full channels
- server-level grants are filtered however they are spelled ('gmail', 'mcp__kubernetes', 'mcp__browser__*')
- bot detection uses the event's bot_id, independent of users_info lookup failures
- a narrowed Bash grant on the claude path is not blocked by the general overlay's bare Bash deny
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import test_engine as engine_fixtures
from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.auth.policy import AccessPolicy
from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.auth.tools import ToolPolicy
from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.slack.listener import EventListener

OWNER = "U_OWNER"
OP = "U_OP"
CTL = "/opt/bot/airflow_ctl.sh"
BASE = ("Read", "Grep")
#: #: Same shape as a profile's owner_tools (server wildcards).
PROFILE_OWNER_TOOLS = (
    "Write", "Edit", "Bash", "WebFetch",
    "mcp__gmail__*", "mcp__kubernetes__*", "mcp__browser__*", "mcp__slack__*",
)
OPERATOR_TOOLS = (
    "Bash", "Edit", "mcp__slack__slack_post_message", "mcp__notion__notion-create-pages",
    "mcp__gmail__*", "mcp__browser__browser_click",
)


def _policy(tmp_path: Path, channels: dict) -> AccessPolicy:
    profile = {
        "name": "example",
        "primary_engine": {"type": "claude", "binary": "claude", "model": "sonnet"},
        "owner_user_id": OWNER,
        "troubleshoot_channel": "C_TROUBLE",
        "airflow_ctl": CTL,
    }
    path = tmp_path / "c.json"
    path.write_text(json.dumps(channels), encoding="utf-8")
    return AccessPolicy(Profile.from_dict(profile), ChannelRegistry(path))


def _list(policy: AccessPolicy, channel: str, user: str, **kw) -> tuple[str, ...]:
    tools = ToolPolicy(
        BASE, PROFILE_OWNER_TOOLS,
        channel_tools=policy.channel_tools_for,
        operator_level=policy.operator_level,
        operator_tools=OPERATOR_TOOLS,
    )
    return tools.tool_list_for(policy.principal_for(channel, user), **kw)


class TestOperatorReceivesOnlyExplicitList:
    def test_owner_wildcard_does_not_go_to_operator(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"operators": ["*"], "operator_full": True}})
        attached_item = set(_list(policy, "C1", OP))
        assert not {"mcp__gmail__*", "mcp__kubernetes__*", "mcp__browser__*", "mcp__slack__*"} & attached_item
        assert {"mcp__slack__slack_post_message", "mcp__notion__notion-create-pages"} <= attached_item

    def test_wildcard_and_browser_control_are_dropped_from_operator_tools(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"operators": [OP]}})
        attached_item = set(_list(policy, "C1", OP))
        assert "mcp__gmail__*" not in attached_item
        assert "mcp__browser__browser_click" not in attached_item
        assert not {"Bash", "Edit"} & attached_item

    def test_operator_full_restores_bare_write_tools_of_the_explicit_list(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"operators": [OP], "operator_full": True}})
        attached_item = set(_list(policy, "C1", OP))
        assert {"Bash", "Edit"} <= attached_item
        assert "Write" not in attached_item

    def test_channel_extra_tools_browser_operation_is_also_dropped_for_non_owners(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"extra_tools": ["mcp__browser__browser_evaluate",
                                                            "mcp__browser__browser_snapshot"]}})
        attached_item = _list(policy, "C1", "U_ANY")
        assert "mcp__browser__browser_evaluate" not in attached_item
        assert "mcp__browser__browser_snapshot" in attached_item
        assert "mcp__browser__browser_evaluate" in _list(policy, "C1", OWNER)

    def test_server_scope_permission_does_not_go_to_operator_even_if_notation_differs(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"operators": [OP], "operator_full": True}})
        tools = ToolPolicy(
            BASE, PROFILE_OWNER_TOOLS,
            channel_tools=policy.channel_tools_for, operator_level=policy.operator_level,
            operator_tools=("gmail", "mcp__kubernetes", "mcp__browser__browser_*", "mcp__*",
                            "mcp__slack__slack_post_message", "Bash"),
        )
        attached_item = tools.tool_list_for(policy.principal_for("C1", OP))
        assert attached_item == ("Read", "Grep", "mcp__slack__slack_post_message", "Bash")

    def test_channel_extra_tools_browser_server_allowance_is_also_dropped_for_non_owners(self, tmp_path: Path) -> None:
        extra = ["browser", "mcp__browser", "mcp__browser__*", "mcp__playwright__*", "mcp__*",
                 "mcp__browser__browser_snapshot"]
        policy = _policy(tmp_path, {"C1": {"extra_tools": extra}})
        attached_item = _list(policy, "C1", "U_ANY")
        assert attached_item == ("Read", "Grep", "mcp__browser__browser_snapshot")
        assert set(extra) <= set(_list(policy, "C1", OWNER))

    def test_application_passes_operator_tools_config_to_policy(self, tmp_path: Path) -> None:
        from test_application import FakeSlackClient, write_profile

        from slack_cli_agent.auth.principal import Principal
        from slack_cli_agent.core.application import Application

        profile = write_profile(tmp_path, settings={
            "base_tools": ["Read"], "owner_tools": ["mcp__gmail__*"],
            "operator_tools": ["mcp__slack__slack_post_message"],
        })
        profile.paths.channels.parent.mkdir(parents=True, exist_ok=True)
        profile.paths.channels.write_text(json.dumps({"C1": {"operators": ["U1"]}}), encoding="utf-8")
        app = Application(profile, FakeSlackClient())
        general = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)
        assert app.tool_policy().tool_list_for(general) == ("Read", "mcp__slack__slack_post_message")


class TestFallbackEngineCodexSandbox:
    def _cmd(self, tmp_path: Path, trust: TrustLevel, names: list[str]) -> list[str]:
        engine = CodexEngine(engine_fixtures.codex_profile(tmp_path, {"sandbox": "workspace-write", "network": True}),
                             engine_fixtures.SETTINGS)
        return engine.build_command(engine_fixtures.request(
            model="gpt-5.6-sol", trust_level=trust, tools=ToolSelection.allow(names),
        ))

    def test_non_owner_is_read_only_even_with_operator_tools(self, tmp_path: Path) -> None:
        for names in (["Read", "mcp__slack__slack_post_message"],
                      ["Read", f"Bash({CTL}:*)"],
                      ["Read", "mcp__notion__notion-create-pages"]):
            cmd = self._cmd(tmp_path, TrustLevel.GENERAL, names)
            assert 'sandbox_mode="read-only"' in cmd, names
            assert "--approve-for-me" not in cmd
            assert "sandbox_workspace_write.network_access=true" not in cmd

    def test_non_owner_in_operator_full_channel_is_also_read_only(self, tmp_path: Path) -> None:
        # # codex does not enforce the allow list and passes every profile MCP server. With workspace-write and
        # # --approve-for-me, gmail send, pods_delete and browser click open up.
        for trust, names in ((TrustLevel.GENERAL, ["Read", "Bash", "mcp__slack__slack_post_message"]),
                             (TrustLevel.GENERAL, ["Read", "Grep", "Bash"]),
                             (TrustLevel.TRUSTED, ["Read", "Edit", "Write", "Bash"])):
            cmd = self._cmd(tmp_path, trust, names)
            assert 'sandbox_mode="read-only"' in cmd, names
            assert "--approve-for-me" not in cmd
            assert "sandbox_workspace_write.network_access=true" not in cmd

    def test_a_non_roster_user_given_bash_by_operator_full_channel_extra_tools_is_still_read_only(
        self, tmp_path: Path,
    ) -> None:
        policy = _policy(tmp_path, {"C1": {"operator_full": True, "extra_tools": ["Bash"]}})
        names = list(_list(policy, "C1", "U_STRANGER"))
        assert "Bash" in names  # tool list unchanged; the sandbox does the blocking
        cmd = self._cmd(tmp_path, TrustLevel.GENERAL, names)
        assert 'sandbox_mode="read-only"' in cmd
        assert "--approve-for-me" not in cmd

    def test_owner_is_profile_sandbox(self, tmp_path: Path) -> None:
        assert 'sandbox_mode="workspace-write"' in self._cmd(
            tmp_path, TrustLevel.OWNER, ["Read", "mcp__slack__slack_post_message"])


class TestBotVerdictMadeFromEvent:
    def test_a_bot_id_event_does_not_become_operator_even_if_the_lookup_fails(self) -> None:
        policy = ToolPolicy(
            base_tools=("Read",), owner_tools=(),
            operator_level=lambda principal, *, is_bot=False: "" if is_bot else "operator",
            operator_tools=("mcp__slack__slack_post_message",),
        )
        pipeline, parts = build_pipeline(
            responses=[ok_response(), ok_response()], tool_policy=policy,
            asker_is_bot=lambda user_id: False,  # users_info lookup failure counts as human
        )
        pipeline.handle(make_ctx(user="UBOT", from_bot=True))
        assert parts["runner"].calls[0].tools.names == ("Read",)

    def test_listener_carries_bot_id_in_the_request(self) -> None:
        ctx = EventListener._context_from_event(
            cast(EventListener, _Listener()),
            {"channel": "C1", "user": "UB", "bot_id": "B1", "ts": "1.0", "text": "x"},
            unaddressed=False, is_dm=False,
        )
        assert ctx.from_bot is True
        assert EventListener._context_from_event(
            cast(EventListener, _Listener()), {"channel": "C1", "user": "U1", "ts": "1.0", "text": "x"},
            unaddressed=False, is_dm=False,
        ).from_bot is False


class _Listener:
    def _bot_user_id(self, bot_id: str) -> str:
        return ""


class TestScopedBashNotBlockedOnSettingsAxis:
    def _deny(self, tmp_path: Path, names: list[str]) -> list[str]:
        profile = engine_fixtures.claude_profile(tmp_path)
        engine_fixtures.TestClaudeEngineBuildCommand.writes_default_settings(profile, {})
        engine_fixtures.TestClaudeEngineBuildCommand.uses_overlay(
            profile, "general", {"permissions": {"deny": ["Bash", "Edit", "Write", "NotebookEdit"]}})
        cmd = ClaudeEngine(profile, engine_fixtures.SETTINGS).build_command(
            engine_fixtures.request(trust_level=TrustLevel.GENERAL, tools=ToolSelection.allow(names)))
        return json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]

    def test_bare_bash_deny_dropped_when_airflow_wrapper_permitted(self, tmp_path: Path) -> None:
        deny = self._deny(tmp_path, ["Read", f"Bash({CTL}:*)"])
        assert "Bash" not in deny
        assert {"Edit", "Write", "NotebookEdit"} <= set(deny)

    def test_without_a_scope_permit_a_bare_bash_is_still_blocked(self, tmp_path: Path) -> None:
        assert "Bash" in self._deny(tmp_path, ["Read", "mcp__slack__slack_post_message"])
