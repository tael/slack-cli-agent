"""A read-only tool bundle must not open the write gate.

ToolSelection.can_act is true when any name falls outside READ_ONLY_TOOLS and
READ_ONLY_MCP_TOOLS. Read wrappers and metabase/notion read tools are outside them,
which made can_act true for non-owner turns with the bundle. claude and gemini engines
use can_act to open the MCP write-gate env (turn_env), so it must stay false for
non-owners. This file checks that boundary through the pipeline and the watch-confirm path.
"""

from __future__ import annotations

from typing import Any

from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.auth.tools import ToolPolicy
from slack_cli_agent.engine.codex import _codex_reads_only
from slack_cli_agent.engine.tool_selection import ToolSelection

_BUNDLE = (
    "mcp__snowflake__run_snowflake_query",
    "mcp__metabase__execute_query",
    "Bash(~/wrap/gh_read.sh:*)",
)


def _policy(**kw: Any) -> ToolPolicy:
    return ToolPolicy(base_tools=("Read", "Grep", "Glob"), readonly_tools=_BUNDLE, **kw)


def test_a_normal_user_turn_that_received_a_bundle_is_not_a_write_turn() -> None:
    pipeline, parts = build_pipeline(responses=[ok_response()], tool_policy=_policy())

    pipeline.handle(make_ctx(user="U1"))

    tools = parts["runner"].calls[0].tools
    assert "Bash(~/wrap/gh_read.sh:*)" in tools.names
    assert tools.can_act is False


def test_a_bot_turn_that_received_a_bundle_is_also_not_a_write_turn() -> None:
    pipeline, parts = build_pipeline(responses=[ok_response()], tool_policy=_policy())

    pipeline.handle(make_ctx(user="U1", from_bot=True))

    assert parts["runner"].calls[0].tools.can_act is False


def test_owner_turn_is_still_a_write_turn() -> None:
    policy = _policy(owner_tools=("Bash",))
    pipeline, parts = build_pipeline(responses=[ok_response()], tool_policy=policy)

    pipeline.handle(make_ctx(user="UOWNER"))

    assert parts["runner"].calls[0].tools.can_act is True


def test_operator_turn_is_a_write_turn_like_mamechi() -> None:
    policy = _policy(
        operator_level=lambda principal, is_bot=False: "operator",
        operator_tools=("mcp__metabase__execute_query",),
    )
    gen = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)
    selection = ToolSelection.from_names(policy.tool_list_for(gen), lookups=policy.lookups_for(gen))
    assert selection.can_act is True


def test_bundle_of_read_only_turn_sets_codex_to_read_only() -> None:
    owner = Principal(user_id="U0", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
    policy = _policy(owner_tools=("Bash",))
    selection = ToolSelection.from_names(
        policy.tool_list_for(owner, readonly=True), lookups=policy.lookups_for(owner, readonly=True),
    )
    assert "Bash(~/wrap/gh_read.sh:*)" in selection.names
    assert selection.can_act is False
    assert _codex_reads_only(selection) is True


def test_watch_check_turn_receives_the_bundle_and_is_not_a_write_turn(tmp_path, monkeypatch) -> None:
    from test_application import FakeSlackClient, _prompt_assembly_stub, write_profile

    from slack_cli_agent.core.application import Application
    from slack_cli_agent.engine.runner import EngineRunner
    from slack_cli_agent.reliability.watchjobs import WatchJob
    from slack_cli_agent.reliability.watchresult import WatchOutcome

    profile = write_profile(tmp_path, settings={"base_tools": ["Read"], "readonly_tools": list(_BUNDLE)})
    app = Application.from_profile(profile, client=FakeSlackClient())
    app._composer = lambda: _prompt_assembly_stub()  # type: ignore[method-assign]
    sent: list[Any] = []
    monkeypatch.setattr(EngineRunner, "run", lambda self, engine, request: sent.append(request))

    app._watch_run_check(WatchJob(
        id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
        created_at=0.0, last_run=None, trust=TrustLevel.GENERAL,
    ), WatchOutcome.UNKNOWN)

    assert "Bash(~/wrap/gh_read.sh:*)" in sent[0].tools.names
    assert sent[0].tools.can_act is False
