"""One place decides the execution guarantees attached to a request.

The criterion is whether the engine must actually enforce the tool permission given to this
request, not the trust tier or how risky the wording is. The only control surface is channel
settings and the task kind.
"""

from __future__ import annotations

import pytest

from slack_cli_agent.auth.execution_policy import NO_TOOLS_POLICY, ExecutionPolicy
from slack_cli_agent.config.channel import (
    TOOL_ENFORCEMENT_AUDITED,
    TOOL_ENFORCEMENT_STRICT,
    ChannelConfig,
)
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.capability import ToolRestriction
from slack_cli_agent.engine.tool_selection import ToolSelection


def channel(**kw: object) -> ChannelConfig:
    return ChannelConfig(channel_id="C1", **kw)  # type: ignore[arg-type]


class TestDefaultIsAuditRelaxation:
    def test_no_channel_config_allows_relaxation(self) -> None:
        requirement = ExecutionPolicy().requirements_for(config=None, tools=ToolSelection.allow(["Read"]))
        assert requirement.tool_restriction is ToolRestriction.EXACT_ALLOWLIST
        assert requirement.downgradable_axes == frozenset({"tool_restriction"})

    def test_audited_channel_same_too(self) -> None:
        requirement = ExecutionPolicy().requirements_for(
            config=channel(tool_enforcement=TOOL_ENFORCEMENT_AUDITED), tools=ToolSelection.allow(["Read"])
        )
        assert requirement.downgradable_axes == frozenset({"tool_restriction"})


class TestForcedChannel:
    def test_strict_gives_no_relaxation(self) -> None:
        requirement = ExecutionPolicy().requirements_for(
            config=channel(tool_enforcement=TOOL_ENFORCEMENT_STRICT), tools=ToolSelection.allow(["Read"])
        )
        assert requirement.tool_restriction is ToolRestriction.EXACT_ALLOWLIST
        assert requirement.downgradable_axes == frozenset()


class TestEmptyToolListMeansNoRequirement:
    def test_empty_list_has_no_boundary_to_enforce(self) -> None:
        requirement = ExecutionPolicy().requirements_for(config=None, tools=ToolSelection.unrestricted())
        assert requirement.tool_restriction is None
        assert requirement.downgradable_axes == frozenset()

    def test_strict_channel_with_an_empty_list_is_no_requirement(self) -> None:
        requirement = ExecutionPolicy().requirements_for(
            config=channel(tool_enforcement=TOOL_ENFORCEMENT_STRICT), tools=ToolSelection.unrestricted()
        )
        assert requirement.tool_restriction is None


class TestPolicyNameRecorded:
    def test_audit_relaxation_remains_as_audited(self) -> None:
        requirement = ExecutionPolicy().requirements_for(config=None, tools=ToolSelection.allow(["Read"]))
        assert requirement.policy == TOOL_ENFORCEMENT_AUDITED

    def test_forced_channel_stays_strict(self) -> None:
        requirement = ExecutionPolicy().requirements_for(
            config=channel(tool_enforcement=TOOL_ENFORCEMENT_STRICT), tools=ToolSelection.allow(["Read"])
        )
        assert requirement.policy == TOOL_ENFORCEMENT_STRICT

    def test_a_case_with_no_requirement_set_because_there_is_no_tool_also_has_a_name(self) -> None:
        requirement = ExecutionPolicy().requirements_for(config=None, tools=ToolSelection.unrestricted())
        assert requirement.policy == NO_TOOLS_POLICY

    def test_requirement_nobody_set_has_empty_name(self) -> None:
        from slack_cli_agent.engine.capability import ExecutionRequirements

        assert ExecutionRequirements().policy == ""


class TestSettingValueValidation:
    @pytest.mark.parametrize("value", ["strinct", "", None, False, 0, ["strict"]])
    def test_blocks_when_key_present_but_value_wrong(self, value: object) -> None:
        with pytest.raises(ConfigError):
            ChannelConfig.from_dict("C1", {"tool_enforcement": value})

    def test_default_is_audited_without_config(self) -> None:
        assert ChannelConfig.from_dict("C1", {}).tool_enforcement == TOOL_ENFORCEMENT_AUDITED
