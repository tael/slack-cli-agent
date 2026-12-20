"""Read-only tool bundle for non-owner turns. The profile supplies the names."""

from __future__ import annotations

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.auth.tools import ToolPolicy
from slack_cli_agent.engine.tool_selection import ToolSelection

_GEN = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)
_OWNER = Principal(user_id="U0", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)

_BUNDLE = (
    "mcp__snowflake__run_snowflake_query",
    "mcp__slack__slack_search",
    "mcp__browser__browser_navigate",
    "mcp__browser__browser_snapshot",
    "Bash(~/wrap/git_read.sh:*)",
)


def _policy(**kw) -> ToolPolicy:
    return ToolPolicy(base_tools=("Read", "Grep", "Glob"), readonly_tools=_BUNDLE, **kw)


def test_lookup_bundle_attached_to_non_owner_turn() -> None:
    tools = _policy().tool_list_for(_GEN)
    for name in _BUNDLE:
        assert name in tools
    assert tools[:3] == ("Read", "Grep", "Glob")


def test_the_lookup_bundle_default_is_empty() -> None:
    assert ToolPolicy(base_tools=("Read", "Grep", "Glob")).tool_list_for(_GEN) == (
        "Read", "Grep", "Glob",
    )


def test_lookup_bundle_attached_to_aside_turn_too() -> None:
    tools = _policy().tool_list_for(_GEN, aside=True)
    assert "mcp__snowflake__run_snowflake_query" in tools


def test_excludes_browser_actions_wildcards_and_bare_write_tools() -> None:
    policy = ToolPolicy(
        base_tools=("Read",),
        readonly_tools=(
            "mcp__snowflake__run_snowflake_query",
            "mcp__browser__browser_click",
            "mcp__browser__browser_type",
            "mcp__browser__browser_evaluate",
            "mcp__gmail__*",
            "kubernetes",
            "mcp__browser",
            "Bash", "Edit", "Write", "NotebookEdit",
            "Bash(~/wrap/git_read.sh:*)",
        ),
    )
    tools = policy.tool_list_for(_GEN)
    assert tools == (
        "Read", "mcp__snowflake__run_snowflake_query", "Bash(~/wrap/git_read.sh:*)",
    )


def test_owner_turn_is_unrelated_to_lookup_bundle() -> None:
    policy = _policy(owner_tools=("Bash", "mcp__snowflake__*"))
    assert policy.tool_list_for(_OWNER) == ("Read", "Grep", "Glob", "Bash", "mcp__snowflake__*")


def test_owner_turn_is_unrelated_to_lookup_bundle_regression() -> None:
    policy = _policy(owner_tools=("Bash",))
    assert ToolSelection.from_names(
        policy.tool_list_for(_OWNER), lookups=policy.lookups_for(_OWNER),
    ).can_act is True


def test_read_only_turn_also_gets_lookup_bundle_like_examplebot() -> None:
    for who in (_GEN, _OWNER):
        tools = _policy().tool_list_for(who, readonly=True)
        for name in _BUNDLE:
            assert name in tools
        assert not any(t.rsplit("__", 1)[-1] in ("browser_click", "browser_type") for t in tools)


def test_a_scoped_bash_leaves_only_the_wrappers_with_a_written_path() -> None:
    """A surviving Bash(curl:*) makes the claude engine lift its bare-Bash deny, so non-owners run it."""
    policy = ToolPolicy(
        base_tools=("Read",),
        readonly_tools=(
            "Bash(curl:*)", "Bash(python3:*)", "Bash(sh:*)",
            "Bash(/bin/sh:*)", "Bash(/usr/bin/python3 -c:*)", "Bash(/usr/bin/env python3:*)",
            "Bash(*)", "Bash(/opt/*:*)", "Bash(~/w/../x/run.sh:*)",
            "Edit(/tmp/**)", "Write(/tmp/x)", "NotebookEdit(/tmp/x)",
            "Bash(~/wrap/git_read.sh:*)", "Bash(~/w/mbs.sh sql:*)",
        ),
    )
    assert policy.tool_list_for(_GEN) == (
        "Read", "Bash(~/wrap/git_read.sh:*)", "Bash(~/w/mbs.sh sql:*)",
    )


def test_application_wires_config_lookup_bundle_to_policy(tmp_path) -> None:
    from test_application import FakeSlackClient, write_profile

    from slack_cli_agent.core.application import Application

    profile = write_profile(
        tmp_path,
        settings={"base_tools": ["Read"], "readonly_tools": ["mcp__snowflake__run_snowflake_query"]},
    )
    app = Application(profile, FakeSlackClient())
    assert "mcp__snowflake__run_snowflake_query" in app.tool_policy().tool_list_for(_GEN)


def test_the_lookup_bundle_of_the_deployment_sample_is_attached_to_a_non_owner_with_no_filtered_item() -> None:
    """Live profiles are gitignored, so the sample is the only place these bundle values get reviewed."""
    import json
    from pathlib import Path

    sample = Path(__file__).resolve().parents[2] / "profiles" / "example.example.json"
    names = tuple(json.loads(sample.read_text(encoding="utf-8"))["settings"]["readonly_tools"])
    policy = ToolPolicy(base_tools=("Read", "Grep", "Glob"), readonly_tools=names)
    tools = policy.tool_list_for(_GEN)
    assert all(name in tools for name in names)
    assert ToolSelection.from_names(tools, lookups=policy.lookups_for(_GEN)).can_act is False


def test_a_general_program_path_and_a_path_outside_home_are_not_a_wrapper() -> None:
    """awk system(), find -exec, sed -i and git run commands or write files, so only home scripts pass."""
    from pathlib import Path

    home = str(Path.home())
    policy = ToolPolicy(
        base_tools=("Read",),
        readonly_tools=(
            "Bash(/usr/bin/awk:*)", "Bash(/usr/bin/find:*)", "Bash(/usr/bin/git:*)",
            "Bash(/usr/bin/sed:*)", "Bash(/bin/ksh93:*)", "Bash(/opt/homebrew/bin/aws:*)",
            "Bash(/usr/local/bin/python3.14:*)", "Bash(/opt/wrap/git_read.sh:*)",
            "Bash(~/.local/bin/awk:*)", f"Bash({home}/.venv/bin/aws:*)",
            "Bash(~/w/ksh93:*)", f"Bash({home}x/run.sh:*)",
            f"Bash({home}/Projects/bot/git_read.sh:*)", "Bash(~/.claude/skills/kibana/kibana.sh:*)",
        ),
    )
    assert policy.tool_list_for(_GEN) == (
        "Read",
        f"Bash({home}/Projects/bot/git_read.sh:*)",
        "Bash(~/.claude/skills/kibana/kibana.sh:*)",
    )
