
from __future__ import annotations

import json
from pathlib import Path

from slack_cli_agent.auth.policy import AccessPolicy
from slack_cli_agent.auth.tools import ToolPolicy
from slack_cli_agent.config.channel import KNOWN_KEYS, ChannelConfig, ChannelRegistry
from slack_cli_agent.config.profile import Profile

OWNER = "U_OWNER"
OP = "U_OP"
OTHER = "U_OTHER"
CTL = "/opt/bot/airflow_ctl.sh"

BASE = ("Read", "Grep")
OWNER_TOOLS = ("Bash", "Edit", "Write", "WebFetch", "mcp__notion__*", "mcp__snowflake-rw__*")
OPERATOR_TOOLS = ("Bash", "Edit", "Write", "WebFetch", "mcp__notion__notion-create-pages")


def _policy(tmp_path: Path, channels: dict, *, airflow_ctl: str | None = CTL) -> AccessPolicy:
    profile = {
        "name": "example",
        "primary_engine": {"type": "claude", "binary": "claude", "model": "sonnet"},
        "owner_user_id": OWNER,
        "troubleshoot_channel": "C_TROUBLE",
    }
    if airflow_ctl:
        profile["airflow_ctl"] = airflow_ctl
    path = tmp_path / "c.json"
    path.write_text(json.dumps(channels), encoding="utf-8")
    return AccessPolicy(Profile.from_dict(profile), ChannelRegistry(path))


def _tools(policy: AccessPolicy) -> ToolPolicy:
    return ToolPolicy(
        BASE, OWNER_TOOLS,
        channel_tools=policy.channel_tools_for,
        operator_level=policy.operator_level,
        operator_tools=OPERATOR_TOOLS,
    )


def _list(policy: AccessPolicy, channel: str, user: str, **kw) -> tuple[str, ...]:
    return _tools(policy).tool_list_for(policy.principal_for(channel, user), **kw)


class TestDeclarationFields:
    def test_role_key_is_read_as_core_field(self) -> None:
        config = ChannelConfig.from_dict("C1", {
            "operators": ["U1", "*"], "airflow_admins": ["U3"], "extra_tools": ["WebSearch", " ", 3],
        })
        assert {"operators", "airflow_admins", "extra_tools"} <= KNOWN_KEYS
        assert config.operators == frozenset({"U1", "*"})
        assert config.airflow_admins == frozenset({"U3"})
        assert config.extra_tools == ("WebSearch",)
        assert config.extra == {}


class TestOperatorTools:
    def test_operators_non_owner_gets_owner_tools_minus_bare_write_tools(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"operators": [OP]}})
        attached_item = _list(policy, "C1", OP)
        assert "WebFetch" in attached_item and "mcp__notion__notion-create-pages" in attached_item
        assert not {"Bash", "Edit", "Write"} & set(attached_item)

    def test_bare_bash_edit_write_attach_only_in_operator_full_channel(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"operators": [OP], "operator_full": True}})
        assert {"Bash", "Edit", "Write"} <= set(_list(policy, "C1", OP))

    def test_owner_tool_missing_from_operator_tools_does_not_go_even_with_operator_full(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"operators": ["*"], "operator_full": True}})
        assert "mcp__snowflake-rw__*" not in _list(policy, "C1", OP)

    def test_an_asterisk_opens_everyone_as_operator(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"operators": ["*"]}})
        assert "mcp__notion__notion-create-pages" in _list(policy, "C1", OTHER)

    def test_a_person_not_on_the_roster_and_another_channel_get_only_the_default_tools(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"operators": [OP]}, "C2": {}})
        assert _list(policy, "C1", OTHER) == BASE
        assert _list(policy, "C2", OP) == BASE

    def test_bot_does_not_become_operator(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"operators": ["*"], "operator_full": True}})
        assert _list(policy, "C1", OP, asker_is_bot=True) == BASE

    def test_operator_tools_not_attached_to_aside_turn(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"operators": [OP]}})
        assert _list(policy, "C1", OP, aside=True) == BASE

    def test_no_write_tool_remains_in_read_only_turn(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"operators": [OP], "operator_full": True}})
        attached_item = _list(policy, "C1", OP, readonly=True)
        assert not {"Bash", "Edit", "Write", "mcp__notion__notion-create-pages"} & set(attached_item)


class TestAirflowAdmin:
    def test_a_person_on_the_roster_gets_only_the_airflow_wrapper_bash(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"airflow_admins": [OP]}})
        assert _list(policy, "C1", OP) == (*BASE, f"Bash({CTL}:*)")
        assert _list(policy, "C1", OTHER) == BASE

    def test_a_profile_without_a_wrapper_path_does_not_attach_one(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"airflow_admins": [OP]}}, airflow_ctl=None)
        assert _list(policy, "C1", OP) == BASE


class TestChannelAddTool:
    def test_attached_as_is_to_anyone(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"extra_tools": ["mcp__openalex__*"]}})
        assert _list(policy, "C1", OTHER) == (*BASE, "mcp__openalex__*")

    def test_attached_to_owner_too(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"extra_tools": ["mcp__openalex__*"]}})
        assert "mcp__openalex__*" in _list(policy, "C1", OWNER)

    def test_a_bare_write_tool_is_dropped_without_operator_full(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, {"C1": {"extra_tools": ["Bash", "mcp__notion__notion-create-pages"]}})
        assert _list(policy, "C1", OTHER) == (*BASE, "mcp__notion__notion-create-pages")
