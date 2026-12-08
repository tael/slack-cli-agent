from __future__ import annotations

import json
from pathlib import Path

from slack_cli_agent.auth.policy import OWNER_EFFORT_MIN, AccessExtension, AccessPolicy
from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.auth.tools import READ_ONLY_TOOLS, SKILL_TOOL, ToolPolicy
from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.config.profile import Profile

OWNER = "U_OWNER"
STRANGER = "U_STRANGER"
TRUSTED_USER = "U_TRUSTED"

MINIMAL_PROFILE = {
    "name": "example",
    "primary_engine": {
        "type": "claude",
        "binary": "claude",
        "model": "sonnet",
        "model_owner": "opus",
    },
    "owner_user_id": OWNER,
    "troubleshoot_channel": "C_TROUBLE",
}


def make_profile() -> Profile:
    return Profile.from_dict(MINIMAL_PROFILE)


def make_channels(path: Path, data: dict) -> ChannelRegistry:
    path.write_text(json.dumps(data), encoding="utf-8")
    return ChannelRegistry(path)


class TestPrincipalFor:
    def test_owner_gets_owner_grade_in_dm(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("D123", OWNER)
        assert principal.trust is TrustLevel.OWNER
        assert principal.is_direct_message is True

    def test_owner_gets_owner_grade_even_in_general_channel(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("C_PUBLIC", OWNER)
        assert principal.trust is TrustLevel.OWNER
        assert principal.is_direct_message is False

    def test_co_owner_is_owner_regardless_of_channel(self, tmp_path: Path) -> None:
        profile = Profile.from_dict({**MINIMAL_PROFILE, "co_owner_user_ids": ["U_CO"]})
        policy = AccessPolicy(profile, make_channels(tmp_path / "c.json", {}))
        assert policy.principal_for("C_PUBLIC", "U_CO").trust is TrustLevel.OWNER
        assert policy.principal_for("D9", "U_CO").trust is TrustLevel.OWNER
        assert policy.principal_for("C_PUBLIC", OWNER).trust is TrustLevel.OWNER
        assert profile.owner_user_ids == frozenset({OWNER, "U_CO"})
        assert profile.owner_user_id == OWNER

    def test_without_co_owner_only_existing_owner_is_owner(self, tmp_path: Path) -> None:
        profile = make_profile()
        assert profile.co_owner_user_ids == frozenset()
        assert profile.owner_user_ids == frozenset({OWNER})
        policy = AccessPolicy(profile, make_channels(tmp_path / "c.json", {}))
        assert policy.principal_for("C_PUBLIC", STRANGER).trust is TrustLevel.GENERAL

    def test_in_channel_trusted_users_means_trusted(self, tmp_path: Path) -> None:
        channels = make_channels(
            tmp_path / "c.json", {"C1": {"trusted_users": [TRUSTED_USER]}}
        )
        policy = AccessPolicy(make_profile(), channels)
        principal = policy.principal_for("C1", TRUSTED_USER)
        assert principal.trust is TrustLevel.TRUSTED

    def test_an_unregistered_user_is_general(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("C1", STRANGER)
        assert principal.trust is TrustLevel.GENERAL

    def test_controller_user_ids_only_taken_in_not_raised_to_owner(self, tmp_path: Path) -> None:
        profile = Profile.from_dict({**MINIMAL_PROFILE, "controller_user_ids": ["U_CTRL"]})
        policy = AccessPolicy(profile, make_channels(tmp_path / "c.json", {}))
        ctrl = policy.principal_for("C1", "U_CTRL")
        assert ctrl.trust is TrustLevel.GENERAL and ctrl.is_controller
        assert policy.accepts_request(ctrl) is True
        assert policy.principal_for("C1", STRANGER).trust is TrustLevel.GENERAL

    def test_without_controller_user_ids_only_owner_is_owner(self, tmp_path: Path) -> None:
        profile = make_profile()
        assert profile.controller_user_ids == frozenset()
        policy = AccessPolicy(profile, make_channels(tmp_path / "c.json", {}))
        assert policy.principal_for("C1", "U_CTRL").trust is TrustLevel.GENERAL


class TestFullAuthorityAndMechanism:
    def test_owner_dm_reveals_structure_because_it_is_top_privilege(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("D1", OWNER)
        assert policy.is_full_authority(principal) is True
        assert policy.may_disclose_mechanism(principal) is True

    def test_owner_in_general_channel_is_not_top_privilege(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("C_PUBLIC", OWNER)
        assert policy.is_full_authority(principal) is False
        assert policy.may_disclose_mechanism(principal) is False

    def test_channel_enabling_structure_disclosure_discloses_even_to_non_owners(self, tmp_path: Path) -> None:
        channels = make_channels(
            tmp_path / "c.json", {"C1": {"disclose_mechanism": True}}
        )
        policy = AccessPolicy(make_profile(), channels)
        principal = policy.principal_for("C1", STRANGER)
        assert policy.may_disclose_mechanism(principal) is True
        assert policy.is_full_authority(principal) is False

    def test_token_usage_status_is_seen_only_in_top_permission_slot(self, tmp_path: Path) -> None:
        channels = make_channels(
            tmp_path / "c.json", {"C1": {"disclose_mechanism": True}}
        )
        policy = AccessPolicy(make_profile(), channels)
        mechanism_open_principal = policy.principal_for("C1", OWNER)
        owner_dm_principal = policy.principal_for("D1", OWNER)
        assert policy.may_see_usage(mechanism_open_principal) is False
        assert policy.may_see_usage(owner_dm_principal) is True

    def test_channel_full_authority_gives_owner_top_permission_like_dm(self, tmp_path: Path) -> None:
        channels = make_channels(tmp_path / "c.json", {"C1": {"full_authority": True}})
        policy = AccessPolicy(make_profile(), channels)
        principal = policy.principal_for("C1", OWNER)
        assert policy.is_full_authority(principal) is True
        assert policy.may_disclose_mechanism(principal) is True
        assert policy.may_see_usage(principal) is True

    def test_non_owner_in_full_authority_channel_is_not_top_permission(self, tmp_path: Path) -> None:
        channels = make_channels(tmp_path / "c.json", {"C1": {"full_authority": True}})
        policy = AccessPolicy(make_profile(), channels)
        principal = policy.principal_for("C1", STRANGER)
        assert policy.is_full_authority(principal) is False
        assert policy.may_see_usage(principal) is False

    def test_controller_is_not_top_permission_even_in_full_authority_channel(self, tmp_path: Path) -> None:
        profile = Profile.from_dict({**MINIMAL_PROFILE, "controller_user_ids": ["U_CTRL"]})
        channels = make_channels(tmp_path / "c.json", {"C1": {"full_authority": True}})
        policy = AccessPolicy(profile, channels)
        principal = policy.principal_for("C1", "U_CTRL")
        assert policy.is_full_authority(principal) is False
        assert policy.may_see_usage(principal) is False


class TestModelFor:
    def test_owner_also_uses_model_set_by_channel(self, tmp_path: Path) -> None:
        channels = make_channels(tmp_path / "c.json", {"C1": {"model": "haiku"}})
        policy = AccessPolicy(make_profile(), channels)
        principal = policy.principal_for("C1", OWNER)
        assert policy.model_for(principal) == "haiku"

    def test_owner_gets_default_model_without_channel_config(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        assert policy.model_for(policy.principal_for("C1", OWNER)) == "sonnet"
        assert policy.model_for(policy.principal_for("D1", OWNER)) == "sonnet"

    def test_advisor_channel_executor_model_comes_before_channel_model(
        self, tmp_path: Path
    ) -> None:
        channels = make_channels(
            tmp_path / "c.json",
            {"C1": {"model": "haiku", "advisor": {"executor": "small"}}},
        )
        policy = AccessPolicy(make_profile(), channels)
        assert policy.model_for(policy.principal_for("C1", OWNER)) == "small"
        assert policy.model_for(policy.principal_for("C1", STRANGER)) == "small"

    def test_advisor_without_executor_follows_channel_model(self, tmp_path: Path) -> None:
        """An advisor dict without an executor does not override the model."""
        channels = make_channels(
            tmp_path / "c.json", {"C1": {"model": "haiku", "advisor": {}}}
        )
        policy = AccessPolicy(make_profile(), channels)
        assert policy.model_for(policy.principal_for("C1", OWNER)) == "haiku"

    def test_advisor_key_missing_or_false_does_not_change_execution_model(self, tmp_path: Path) -> None:
        channels = make_channels(
            tmp_path / "c.json", {"C1": {"model": "haiku"}, "C2": {"model": "haiku", "advisor": False}}
        )
        policy = AccessPolicy(make_profile(), channels)
        assert policy.model_for(policy.principal_for("C1", OWNER)) == "haiku"
        assert policy.model_for(policy.principal_for("C2", OWNER)) == "haiku"

    def test_non_dict_advisor_is_ignored(self, tmp_path: Path) -> None:
        channels = make_channels(
            tmp_path / "c.json", {"C1": {"model": "haiku", "advisor": "small"}}
        )
        policy = AccessPolicy(make_profile(), channels)
        assert policy.model_for(policy.principal_for("C1", OWNER)) == "haiku"

    def test_general_user_uses_model_set_by_channel(self, tmp_path: Path) -> None:
        channels = make_channels(tmp_path / "c.json", {"C1": {"model": "haiku"}})
        policy = AccessPolicy(make_profile(), channels)
        principal = policy.principal_for("C1", STRANGER)
        assert policy.model_for(principal) == "haiku"

    def test_no_channel_config_gives_default_model(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("C1", STRANGER)
        assert policy.model_for(principal) == "sonnet"


class TestEffortFor:
    def test_ultrathink_raises_to_high(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("C1", STRANGER)
        assert policy.effort_for(principal, "ultrathink 로 봐줘") == "high"

    def test_channel_value_below_owner_floor_is_raised_to_the_floor(self, tmp_path: Path) -> None:
        channels = make_channels(tmp_path / "c.json", {"C1": {"effort": "low"}})
        policy = AccessPolicy(make_profile(), channels)
        principal = policy.principal_for("C1", OWNER)
        assert policy.effort_for(principal, "그냥 물음") == OWNER_EFFORT_MIN

    def test_general_user_uses_channel_value_as_is(self, tmp_path: Path) -> None:
        channels = make_channels(tmp_path / "c.json", {"C1": {"effort": "low"}})
        policy = AccessPolicy(make_profile(), channels)
        principal = policy.principal_for("C1", STRANGER)
        assert policy.effort_for(principal, "그냥 물음") == "low"

    def test_no_channel_value_gives_default_medium(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("C1", STRANGER)
        assert policy.effort_for(principal, "그냥 물음") == "medium"

    def test_owner_keeps_channel_value_as_is_if_already_at_or_above_floor(self, tmp_path: Path) -> None:
        channels = make_channels(tmp_path / "c.json", {"C1": {"effort": "xhigh"}})
        policy = AccessPolicy(make_profile(), channels)
        principal = policy.principal_for("C1", OWNER)
        assert policy.effort_for(principal, "그냥 물음") == "xhigh"


class TestAccessExtension:
    class _OrgToolExtension(AccessExtension):
        def __init__(self, admins: set[str]) -> None:
            self._admins = admins

        def applies(self, principal: Principal, prompt: str = "") -> bool:
            return principal.user_id in self._admins

        def extra_tools(self, principal: Principal):
            return ("Bash(ops_ctl.sh:*)",)

    def test_structure_disclosure_opens_when_the_extension_applies(self, tmp_path: Path) -> None:
        ext = self._OrgToolExtension({STRANGER})
        policy = AccessPolicy(
            make_profile(), make_channels(tmp_path / "c.json", {}), extensions=(ext,)
        )
        principal = policy.principal_for("C1", STRANGER)
        assert policy.may_disclose_mechanism(principal) is True

    def test_follows_the_default_when_the_extension_does_not_apply(self, tmp_path: Path) -> None:
        ext = self._OrgToolExtension({"다른_사람"})
        policy = AccessPolicy(
            make_profile(), make_channels(tmp_path / "c.json", {}), extensions=(ext,)
        )
        principal = policy.principal_for("C1", STRANGER)
        assert policy.may_disclose_mechanism(principal) is False


class TestToolPolicy:
    BASE = ("Read", "Grep")
    OWNER_EXTRA = ("Bash", "Edit")

    def test_read_only_removes_write_tools_even_if_in_default_tools(self, tmp_path: Path) -> None:
        """Read-only must strip write tools even when base_tools lists them."""
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("D1", OWNER)
        tools = ToolPolicy(("Read", "Bash", "Grep", "Write", "Edit"), self.OWNER_EXTRA)
        assert tools.tools_for(principal, readonly=True) == "Read,Grep"

    def test_keeps_default_tools_as_is_if_not_read_only(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("C1", STRANGER)
        tools = ToolPolicy(("Read", "Bash"), self.OWNER_EXTRA)
        assert tools.tools_for(principal) == "Read,Bash"

    def test_an_unknown_tool_is_not_treated_as_read_only(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("D1", OWNER)
        tools = ToolPolicy(("Read", "mcp__github__create_pull_request"), self.OWNER_EXTRA)
        assert tools.tools_for(principal, readonly=True) == "Read"

    def test_does_not_attach_skill_to_read_only_turn(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("D1", OWNER)
        tools = ToolPolicy(self.BASE, self.OWNER_EXTRA)
        attached_item = tools.tool_list_for(principal, readonly=True, skills_enabled=True)
        assert SKILL_TOOL not in attached_item

    def test_not_empty_list_when_read_only_filters_out_everything(self, tmp_path: Path) -> None:
        """An empty tool list means no restriction, so read-only must fall back to READ_ONLY_TOOLS."""
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("D1", OWNER)
        tools = ToolPolicy(("Bash", "Write"), self.OWNER_EXTRA)
        assert tools.tool_list_for(principal, readonly=True) == READ_ONLY_TOOLS

    def test_only_default_tools_attached_if_read_only(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("D1", OWNER)
        tools = ToolPolicy(self.BASE, self.OWNER_EXTRA)
        assert tools.tools_for(principal, readonly=True) == "Read,Grep"

    def test_owner_gets_owner_tools_added(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("D1", OWNER)
        tools = ToolPolicy(self.BASE, self.OWNER_EXTRA)
        assert tools.tools_for(principal) == "Read,Grep,Bash,Edit"

    def test_general_user_gets_only_default_tools_attached(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("C1", STRANGER)
        tools = ToolPolicy(self.BASE, self.OWNER_EXTRA)
        assert tools.tools_for(principal) == "Read,Grep"

    def test_extension_tools_are_added_when_the_extension_applies(self, tmp_path: Path) -> None:
        class _Ext(AccessExtension):
            def applies(self, principal: Principal, prompt: str = "") -> bool:
                return principal.user_id == STRANGER

            def extra_tools(self, principal: Principal):
                return ("Bash(ops_ctl.sh:*)",)

        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("C1", STRANGER)
        tools = ToolPolicy(self.BASE, self.OWNER_EXTRA, extensions=(_Ext(),))
        assert tools.tools_for(principal) == "Read,Grep,Bash(ops_ctl.sh:*)"

    def test_non_aside_with_skills_on_adds_skill(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("C1", STRANGER)
        tools = ToolPolicy(self.BASE)
        assert tools.tools_for(principal, skills_enabled=True) == "Read,Grep,Skill"

    def test_aside_not_attached_even_with_skills_on(self, tmp_path: Path) -> None:
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        principal = policy.principal_for("C1", STRANGER)
        tools = ToolPolicy(self.BASE)
        assert (
            tools.tools_for(principal, aside=True, skills_enabled=True) == "Read,Grep"
        )


class TestPerChannelUserTools:
    """Owners already get owner tools, so this table does not apply to them."""

    def _policy(self, tmp_path: Path) -> AccessPolicy:
        channels = {"C1": {"user_tools": {STRANGER: ["Bash(airflow_ctl.sh:*)"]}}}
        return AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", channels))

    def test_if_on_the_roster_that_tool_is_attached(self, tmp_path: Path) -> None:
        policy = self._policy(tmp_path)
        principal = policy.principal_for("C1", STRANGER)
        tools = ToolPolicy(("Read",), channel_tools=policy.channel_tools_for)

        assert tools.tools_for(principal) == "Read,Bash(airflow_ctl.sh:*)"

    def test_it_is_not_attached_for_a_user_not_on_the_roster(self, tmp_path: Path) -> None:
        policy = self._policy(tmp_path)
        principal = policy.principal_for("C1", TRUSTED_USER)
        tools = ToolPolicy(("Read",), channel_tools=policy.channel_tools_for)

        assert tools.tools_for(principal) == "Read"

    def test_does_not_attach_in_another_channel(self, tmp_path: Path) -> None:
        policy = self._policy(tmp_path)
        principal = policy.principal_for("C2", STRANGER)
        tools = ToolPolicy(("Read",), channel_tools=policy.channel_tools_for)

        assert tools.tools_for(principal) == "Read"

    def test_not_attached_to_read_only_turn(self, tmp_path: Path) -> None:
        policy = self._policy(tmp_path)
        principal = policy.principal_for("C1", STRANGER)
        tools = ToolPolicy(("Read",), channel_tools=policy.channel_tools_for)

        assert tools.tools_for(principal, readonly=True) == "Read"

    def test_does_not_press_owner(self, tmp_path: Path) -> None:
        policy = self._policy(tmp_path)
        principal = policy.principal_for("C1", OWNER)
        tools = ToolPolicy(("Read",), ("Bash",), channel_tools=policy.channel_tools_for)

        assert tools.tools_for(principal) == "Read,Bash"


class TestOwnerFullAuthorityChannelFlagAndToolName:
    """With operator_full off, bare Bash/Edit/Write/NotebookEdit in user_tools must not reach non-owners.

    Bare names are the only path into the engine settings layer; scoped names such as
    `Bash(airflow_ctl.sh:*)` are never filtered.
    """

    def _channel(self, tmp_path: Path, **channel_config: object) -> AccessPolicy:
        channels = {"C1": {"user_tools": {STRANGER: ["Bash", "Edit", "Read"]}, **channel_config}}
        return AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", channels))

    def test_operator_full_off_drops_bare_name_tools(self, tmp_path: Path) -> None:
        policy = self._channel(tmp_path)
        principal = policy.principal_for("C1", STRANGER)
        assert policy.channel_tools_for(principal) == ("Read",)

    def test_operator_full_on_also_sends_bare_name_tools(self, tmp_path: Path) -> None:
        policy = self._channel(tmp_path, operator_full=True)
        principal = policy.principal_for("C1", STRANGER)
        assert policy.channel_tools_for(principal) == ("Bash", "Edit", "Read")

    def test_a_bash_narrowed_in_scope_goes_out_regardless_of_operator_full(self, tmp_path: Path) -> None:
        channels = {"C1": {"user_tools": {STRANGER: ["Bash(airflow_ctl.sh:*)"]}}}
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", channels))
        principal = policy.principal_for("C1", STRANGER)
        assert policy.channel_tools_for(principal) == ("Bash(airflow_ctl.sh:*)",)

    def test_dropped_even_if_trusted_when_operator_full_is_off(self, tmp_path: Path) -> None:
        channels = {"C1": {"trusted_users": [TRUSTED_USER], "user_tools": {TRUSTED_USER: ["Bash"]}}}
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", channels))
        principal = policy.principal_for("C1", TRUSTED_USER)
        assert principal.trust is TrustLevel.TRUSTED
        assert policy.channel_tools_for(principal) == ()


class TestReadOnlyMcpTools:
    """Watch-check turns are read-only but still need the Slack/Jira/Snowflake lookup tools."""

    def _principal(self, tmp_path: Path):
        policy = AccessPolicy(make_profile(), make_channels(tmp_path / "c.json", {}))
        return policy.principal_for("D1", OWNER)

    def test_only_lookup_tools_remain_if_server_wildcard(self, tmp_path: Path) -> None:
        tools = ToolPolicy(("Read", "Bash", "mcp__slack__*", "mcp__snowflake__*", "mcp__metabase__*"))
        attached_item = tools.tool_list_for(self._principal(tmp_path), readonly=True)
        assert "mcp__slack__slack_thread_replies" in attached_item
        assert "mcp__snowflake__run_snowflake_query" in attached_item
        assert "mcp__slack__slack_post_message" not in attached_item
        assert not any(name.startswith("mcp__metabase__") for name in attached_item)
        assert "Bash" not in attached_item

    def test_does_not_add_a_server_that_is_not_in_the_profile(self, tmp_path: Path) -> None:
        tools = ToolPolicy(("Read", "mcp__snowflake-rw__*"))
        attached_item = tools.tool_list_for(self._principal(tmp_path), readonly=True)
        assert not any(name.startswith("mcp__") for name in attached_item)

    def test_a_turn_with_only_lookup_tools_is_not_an_action_turn(self) -> None:
        from slack_cli_agent.engine.tool_selection import ToolSelection

        assert not ToolSelection.allow(["Read", "mcp__slack__slack_thread_replies"]).can_act
        assert ToolSelection.allow(["Read", "mcp__slack__slack_post_message"]).can_act

    def test_server_placed_in_owner_tool_remains_in_owner_watch(self, tmp_path: Path) -> None:
        tools = ToolPolicy(("Read", "Grep"), ("Bash", "mcp__slack__*"))
        attached_item = tools.tool_list_for(self._principal(tmp_path), readonly=True)
        assert "mcp__slack__slack_thread_replies" in attached_item
        assert "Bash" not in attached_item
