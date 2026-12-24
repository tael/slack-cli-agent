from __future__ import annotations

from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_support import swap

from slack_cli_agent.auth.tools import ToolPolicy
from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.engine.tool_selection import ToolAccess


def test_general_user_receives_only_default_tools() -> None:
    policy = ToolPolicy(base_tools=("Read", "Grep"), owner_tools=("Write", "Edit"))
    pipeline, parts = build_pipeline(responses=[ok_response()], tool_policy=policy)

    pipeline.handle(make_ctx(user="U1"))

    assert parts["runner"].calls[0].tools.names == ("Read", "Grep")


def test_owner_gets_owner_tools_too() -> None:
    policy = ToolPolicy(base_tools=("Read", "Grep"), owner_tools=("Write", "Edit"))
    pipeline, parts = build_pipeline(responses=[ok_response()], tool_policy=policy)

    pipeline.handle(make_ctx(user="UOWNER"))

    assert parts["runner"].calls[0].tools.names == ("Read", "Grep", "Write", "Edit")


def test_enabling_skills_in_the_channel_attaches_skill() -> None:
    policy = ToolPolicy(base_tools=("Read",))
    pipeline, parts = build_pipeline(
        responses=[ok_response()],
        channels={"C1": ChannelConfig(channel_id="C1", name="테스트", skills=True)},
        tool_policy=policy,
    )

    pipeline.handle(make_ctx(user="U1"))

    assert parts["runner"].calls[0].tools.names == ("Read", "Skill")


def test_without_a_policy_the_tool_list_is_empty() -> None:
    pipeline, parts = build_pipeline(responses=[ok_response()])

    pipeline.handle(make_ctx(user="U1"))

    assert parts["runner"].calls[0].tools.access is ToolAccess.UNRESTRICTED


def test_application_assembles_config_tools_into_policy(tmp_path) -> None:
    from test_application import FakeSlackClient, write_profile

    from slack_cli_agent.auth.principal import Principal, TrustLevel
    from slack_cli_agent.core.application import Application

    profile = write_profile(
        tmp_path,
        settings={"base_tools": ["Read", "Grep"], "owner_tools": ["Write", "Edit"]},
    )
    app = Application(profile, FakeSlackClient())

    policy = app.tool_policy()
    owner = Principal(user_id="UOWNER", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
    general = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)

    assert policy.tool_list_for(general) == ("Read", "Grep")
    assert policy.tool_list_for(owner) == ("Read", "Grep", "Write", "Edit")
    assert app.pipeline()._basis._tool_policy is policy


def test_application_wires_per_channel_user_tools_into_policy(tmp_path) -> None:
    import json

    from test_application import FakeSlackClient, write_profile

    from slack_cli_agent.auth.principal import Principal, TrustLevel
    from slack_cli_agent.core.application import Application

    profile = write_profile(tmp_path, settings={"base_tools": ["Read"], "owner_tools": []})
    profile.paths.channels.parent.mkdir(parents=True, exist_ok=True)
    profile.paths.channels.write_text(
        json.dumps({"C1": {"user_tools": {"U1": ["Bash(ops_ctl.sh:*)"]}}}, ensure_ascii=False),
        encoding="utf-8",
    )
    app = Application(profile, FakeSlackClient())

    general = Principal(
        user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False
    )

    assert app.tool_policy().tool_list_for(general) == ("Read", "Bash(ops_ctl.sh:*)")


def test_delegation_verdict_passes_request_message_ts_into_engine_request() -> None:
    from pipeline_builders import FakeAccessPolicy

    from slack_cli_agent.auth.principal import Principal, TrustLevel

    seen: list[str] = []

    class Delegating(FakeAccessPolicy):
        def principal_for(self, channel: str, user: str, message_ts: str = "", bot_id: str = "") -> Principal:
            seen.append(message_ts)
            return Principal(user_id=user, channel=channel, trust=TrustLevel.GENERAL,
                             is_direct_message=False, is_controller=True, delegated=True)

    policy = ToolPolicy(
        base_tools=("Read",), owner_tools=("Write", "mcp__jira__*"),
        operator_level=lambda p, is_bot=False: "operator" if p.delegated else "",
        operator_tools=("Write", "mcp__jira__create_issue"),
    )
    pipeline, parts = build_pipeline(responses=[ok_response()], tool_policy=policy)
    swap(pipeline, access=Delegating())

    pipeline.handle(make_ctx(user="U_CTRL", ts="1700000009.000900"))

    call = parts["runner"].calls[0]
    assert "1700000009.000900" in seen
    assert call.delegated is True
    assert call.trust_level is TrustLevel.GENERAL
    assert call.tools.names == ("Read", "Write", "mcp__jira__*")


def test_delegation_turn_assembles_guideline_as_bot_speaker_and_operator() -> None:
    """The controller is a bot account, so it counts as a bot speaker even if the bots_info check fails."""
    from pipeline_builders import FakeAccessPolicy

    from slack_cli_agent.auth.principal import Principal, TrustLevel

    class Delegating(FakeAccessPolicy):
        def principal_for(self, channel: str, user: str, message_ts: str = "", bot_id: str = "") -> Principal:
            return Principal(user_id=user, channel=channel, trust=TrustLevel.GENERAL,
                             is_direct_message=False, is_controller=True, delegated=True)

    pipeline, parts = build_pipeline(responses=[ok_response()])
    swap(pipeline, access=Delegating())
    swap(pipeline, asker_is_bot=lambda user: False)

    pipeline.handle(make_ctx(user="U_CTRL", ts="1700000009.000900"))

    composed = parts["composer"].contexts[0]
    assert composed.asker_is_bot is True
    assert composed.operator is True


def _controller_access(delegated: bool = False):
    from pipeline_builders import FakeAccessPolicy

    from slack_cli_agent.auth.principal import Principal, TrustLevel

    class Controller(FakeAccessPolicy):
        def principal_for(self, channel: str, user: str, message_ts: str = "", bot_id: str = "") -> Principal:
            return Principal(user_id=user, channel=channel, trust=TrustLevel.GENERAL,
                             is_direct_message=False, is_controller=True, delegated=delegated)

    return Controller()


def test_controller_bot_gets_same_tools_as_general_user_without_delegation() -> None:
    """A controller mention without a ledger gets the same tools and operator judgment as a human."""
    policy = ToolPolicy(
        base_tools=("Read",),
        readonly_tools=("Bash(~/wrap/git_read.sh:*)",),
        operator_level=lambda p, is_bot=False: "" if is_bot else "operator",
        operator_tools=("mcp__jira__create_issue",),
    )
    pipeline, parts = build_pipeline(
        responses=[ok_response()],
        channels={"C1": ChannelConfig(channel_id="C1", name="테스트", operators=frozenset({"*"}))},
        tool_policy=policy,
    )
    swap(pipeline, access=_controller_access())
    swap(pipeline, asker_is_bot=lambda user: True)

    pipeline.handle(make_ctx(user="U_CTRL", from_bot=True))

    names = parts["runner"].calls[0].tools.names
    assert "Bash(~/wrap/git_read.sh:*)" in names
    assert "mcp__jira__create_issue" in names
    composed = parts["composer"].contexts[0]
    assert composed.asker_is_bot is True
    assert composed.operator is True


def test_non_controller_bot_is_still_bot_grade() -> None:
    policy = ToolPolicy(
        base_tools=("Read",),
        readonly_tools=("Bash(~/wrap/git_read.sh:*)",),
        operator_level=lambda p, is_bot=False: "" if is_bot else "operator",
        operator_tools=("mcp__jira__create_issue",),
    )
    pipeline, parts = build_pipeline(
        responses=[ok_response()],
        channels={"C1": ChannelConfig(channel_id="C1", name="테스트", operators=frozenset({"*"}))},
        tool_policy=policy,
    )
    swap(pipeline, asker_is_bot=lambda user: True)

    pipeline.handle(make_ctx(user="U_OTHERBOT", from_bot=True))

    names = parts["runner"].calls[0].tools.names
    assert not [n for n in names if n.startswith("Bash")]
    assert "mcp__jira__create_issue" not in names
