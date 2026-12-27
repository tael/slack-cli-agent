"""trusted_delegate_bots: a listed bot's mention skips the peer cap and opens a delegated turn."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from identity_support import fake_identity
from test_auth import MINIMAL_PROFILE, make_channels

from slack_cli_agent.auth.policy import AccessPolicy, turn_tier
from slack_cli_agent.auth.principal import TrustLevel, TurnTier
from slack_cli_agent.auth.tools import ToolPolicy
from slack_cli_agent.config.channel import ChannelConfig, is_trusted_delegate
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.guard.mentions import PeerExchangeLimiter
from slack_cli_agent.slack.listener import EventListener

USER = "U_trusted"
BOT = "B_trusted"


def _profile(**extra) -> Profile:
    return Profile.from_dict({**MINIMAL_PROFILE, **extra})


def _limiter(trusted=()) -> PeerExchangeLimiter:
    return PeerExchangeLimiter(
        limit=1,
        trusted=lambda ch, user, bot: is_trusted_delegate(frozenset(trusted), None, user, bot),
    )


def test_user_id_match_skips_count() -> None:
    lim = _limiter({USER})
    assert all(lim.allowed("t", "C1", user=USER, bot_id="BX") for _ in range(5))
    assert lim.count("t") == 0


def test_bot_id_match_skips_count() -> None:
    lim = _limiter({BOT})
    assert all(lim.allowed("t", "C1", user="UX", bot_id=BOT) for _ in range(5))
    assert lim.count("t") == 0


def test_untrusted_bot_still_capped() -> None:
    lim = _limiter({USER})
    assert [lim.allowed("t", "C1", user="UOTHER", bot_id="BOTHER") for _ in range(3)] == [True, False, False]


def test_default_empty_keeps_current_behaviour() -> None:
    assert [PeerExchangeLimiter(limit=1).allowed("t", "C1", user=USER, bot_id=BOT) for _ in range(1)] == [True]
    lim = PeerExchangeLimiter(limit=1)
    assert [lim.allowed("t", "C1", user=USER, bot_id=BOT) for _ in range(3)] == [True, False, False]


def test_union_of_profile_and_channel() -> None:
    cfg = ChannelConfig.from_dict("C1", {"trusted_delegate_bots": [BOT]})
    assert is_trusted_delegate(frozenset({USER}), cfg, USER, "")
    assert is_trusted_delegate(frozenset({USER}), cfg, "", BOT)
    assert not is_trusted_delegate(frozenset({USER}), cfg, "UZ", "BZ")
    assert not is_trusted_delegate(frozenset(), None, USER, BOT)


def test_parsing_ignores_bad_values() -> None:
    assert _profile(trusted_delegate_bots="U1").trusted_delegate_bots == frozenset()
    assert _profile(trusted_delegate_bots=[USER, "", None, 5]).trusted_delegate_bots == frozenset({USER, "5"})
    assert _profile().trusted_delegate_bots == frozenset()
    assert ChannelConfig.from_dict("C1", {"trusted_delegate_bots": {"a": 1}}).trusted_delegate_bots == frozenset()
    assert ChannelConfig.from_dict("C1", {}).trusted_delegate_bots == frozenset()


def test_trusted_bot_turn_is_delegated_and_gets_owner_tools(tmp_path: Path) -> None:
    policy = AccessPolicy(_profile(trusted_delegate_bots=[USER]), make_channels(tmp_path / "c.json", {}))
    principal = policy.principal_for("C1", USER, "1.0")
    assert principal.delegated and principal.is_controller and principal.standing_delegate
    assert principal.trust is TrustLevel.GENERAL
    assert turn_tier(principal, None, full_authority=False, delegated=principal.delegated) is TurnTier.DELEGATED
    tools = ToolPolicy(("Read",), ("Write", "Bash"))
    assert "Write" in tools.tool_list_for(principal, asker_is_bot=True)


def test_trusted_by_bot_id_and_channel_list(tmp_path: Path) -> None:
    channels = make_channels(tmp_path / "c.json", {"C1": {"trusted_delegate_bots": [BOT]}})
    policy = AccessPolicy(_profile(), channels)
    assert policy.principal_for("C1", "UX", "1.0", bot_id=BOT).delegated
    assert not policy.principal_for("C2", "UX", "1.0", bot_id=BOT).delegated


def test_ordinary_bot_stays_read_only(tmp_path: Path) -> None:
    policy = AccessPolicy(_profile(trusted_delegate_bots=[USER]), make_channels(tmp_path / "c.json", {}))
    principal = policy.principal_for("C1", "UOTHER", "1.0", bot_id="BOTHER")
    assert not principal.delegated and not principal.is_controller
    tools = ToolPolicy(("Read", "Bash"), ("Write",))
    assert "Write" not in tools.tool_list_for(principal, asker_is_bot=True)


def test_listener_passes_trusted_bot_over_the_cap() -> None:
    lim = PeerExchangeLimiter(
        limit=1,
        trusted=lambda ch, user, bot: is_trusted_delegate(frozenset({BOT}), None, user, bot),
    )
    obj = EventListener.__new__(EventListener)
    obj._identity = fake_identity("UBOT")
    obj._owner_user_id = ""
    obj._peer_limiter = lim
    stub: Any = obj  # mypy rejects method assignment, so view it as Any
    stub._observed = lambda event: False
    stub._context_from_event = lambda event, **kw: event
    stub._audit = lambda *a, **k: None
    obj._peer_limit_notice = None
    event = {"bot_id": BOT, "user": "UX", "text": "<@UBOT> hi", "channel": "C1", "ts": "1.0"}
    assert all(obj.from_app_mention(event) is not None for _ in range(4))
    other = {**event, "bot_id": "BOTHER"}
    assert [obj.from_app_mention(other) is not None for _ in range(3)] == [True, False, False]


def test_only_a_delegated_bot_in_profile_edit_bots_is_a_profile_editor(tmp_path: Path) -> None:
    channels = make_channels(tmp_path / "c.json", {
        "C1": {"trusted_delegate_bots": [USER, "U_other"], "profile_edit_bots": [USER, "U_human"]},
        "C2": {"trusted_delegate_bots": [USER], "profile_edit_bots": USER},
    })
    policy = AccessPolicy(_profile(), channels)
    listed = policy.principal_for("C1", USER, "1.0")
    assert listed.profile_editor and listed.trust is TrustLevel.GENERAL
    for channel, user in (("C1", "U_other"), ("C1", "U_human"), ("C1", "U_stranger"), ("C2", USER), ("C3", USER)):
        assert not policy.principal_for(channel, user, "1.0").profile_editor


def test_turn_marker_goes_to_the_listed_bot_only(tmp_path: Path) -> None:
    from pipeline_builders import make_ctx

    from slack_cli_agent.core.pipeline_env import EngineEnv

    policy = AccessPolicy(_profile(), make_channels(tmp_path / "c.json", {
        "C1": {"trusted_delegate_bots": [USER, "U_other"], "profile_edit_bots": [USER]},
    }))
    builder = object.__new__(EngineEnv)
    builder._restart_env = {}
    ctx = make_ctx(channel="C1", user=USER)
    turn = f"{ctx.channel}:{ctx.ts}"
    assert builder._owner_restart_env(ctx, policy.principal_for("C1", USER, ctx.ts)) == {"SCA_PROFILE_EDIT_TURN": turn}
    for user in ("U_other", "U_stranger"):
        assert builder._owner_restart_env(ctx, policy.principal_for("C1", user, ctx.ts)) == {}
