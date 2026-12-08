"""Always-allowed skill permission.

Designated skills are allowed as `Skill(<name>)` even in channels with skills
off, while the broad `Skill` tool is attached only where skills are on. The
mechanism is shared; which skills are always-on is org config.
"""

from __future__ import annotations

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.auth.tools import ToolPolicy

_GEN = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)


def test_always_on_skill_is_granted_even_in_channel_with_skills_off() -> None:
    policy = ToolPolicy(
        base_tools=("Read",), always_skills=("metabase", "askdata-order-lookup")
    )
    tools = policy.tool_list_for(_GEN, skills_enabled=False)
    assert "Skill(metabase)" in tools
    assert "Skill(askdata-order-lookup)" in tools


def test_always_on_skill_default_is_none() -> None:
    policy = ToolPolicy(base_tools=("Read",))
    assert policy.tool_list_for(_GEN, skills_enabled=False) == ("Read",)


def test_when_a_broad_skill_is_on_individual_grants_are_omitted() -> None:
    # The broad Skill grant already covers every name, so no duplicate grant is added.
    policy = ToolPolicy(base_tools=("Read",), always_skills=("metabase",))
    tools = policy.tool_list_for(_GEN, skills_enabled=True)
    assert "Skill" in tools
    assert "Skill(metabase)" not in tools


def test_standing_skill_also_dropped_from_read_only_turn() -> None:
    # A read-only turn (watch checks etc.) gets no skills at all.
    policy = ToolPolicy(base_tools=("Read",), always_skills=("metabase",))
    tools = policy.tool_list_for(_GEN, readonly=True)
    assert all("Skill" not in t for t in tools)


def test_application_wires_config_always_skills_to_policy(tmp_path) -> None:
    from test_application import FakeSlackClient, write_profile

    from slack_cli_agent.core.application import Application

    profile = write_profile(
        tmp_path, settings={"base_tools": ["Read"], "always_skills": ["metabase"]}
    )
    app = Application(profile, FakeSlackClient())
    general = Principal(
        user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False
    )
    tools = app.tool_policy().tool_list_for(general, skills_enabled=False)
    assert "Skill(metabase)" in tools
