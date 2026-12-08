"""Bash is never attached to a bot-identity request, in any form.

If Bash(<wrapper>:*) from the lookup bundle is in the tool list, engine/claude.py
lifts the bare Bash deny of the general overlay, and Claude Code then runs
read commands such as date in an undenied Bash regardless of the allow list.
"""

from __future__ import annotations

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.auth.tools import ToolPolicy

_GEN = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)

_BUNDLE = (
    "mcp__snowflake__run_snowflake_query",
    "Bash(~/wrap/git_read.sh:*)",
)


def _policy() -> ToolPolicy:
    return ToolPolicy(
        base_tools=("Read", "Grep", "Glob"),
        readonly_tools=_BUNDLE,
        channel_tools=lambda principal: ("Bash(~/wrap/chan.sh:*)", "mcp__openalex__search"),
    )


def test_bot_request_gets_no_bash_tool() -> None:
    tools = _policy().tool_list_for(_GEN, asker_is_bot=True)
    assert not [name for name in tools if name.split("(", 1)[0] == "Bash"]
    assert "mcp__snowflake__run_snowflake_query" in tools
    assert "mcp__openalex__search" in tools


def test_lookup_wrapper_of_human_request_is_attached_as_is() -> None:
    tools = _policy().tool_list_for(_GEN, asker_is_bot=False)
    assert "Bash(~/wrap/git_read.sh:*)" in tools
    assert "Bash(~/wrap/chan.sh:*)" in tools
