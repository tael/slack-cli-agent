"""B15: peer-bot revival guidance.

A bot that has gone down cannot announce its own death. The person asks the
surviving peer, which must be told — in words — how to look at the peer's
state, pid, logs and how to restart it. Permission without this note means the
model assumes everything outside its own state dir is blocked and never tries.
"""

from __future__ import annotations

from pathlib import Path

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.profile import PeerProfile, Profile, default_work_root
from slack_cli_agent.plugin.peer import PeerRecoverySection
from slack_cli_agent.prompt.sections import CompositionContext


def _peer() -> PeerProfile:
    return PeerProfile(
        name="examplebot",
        display_name="마메치",
        state_dir=Path("/home/example/.examplebot"),
        work_root=default_work_root("examplebot"),
        launch_label="local.examplebot",
    )


def _ctx(trust: TrustLevel, *, dm: bool = True) -> CompositionContext:
    principal = Principal(user_id="U_OWNER", channel="C1", trust=trust, is_direct_message=dm)
    return CompositionContext(principal=principal)


def test_peer_profile_parsed_from_dict() -> None:
    data = {
        "name": "guchipachi",
        "primary_engine": {"type": "codex", "binary": "codex", "model": "gpt-5"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "peer": {
            "name": "examplebot",
            "display_name": "마메치",
            "state_dir": "/home/example/.examplebot",
            "work_root": "/home/example/.examplebot/work",
            "launch_label": "local.examplebot",
        },
    }
    profile = Profile.from_dict(data)
    assert profile.peer is not None
    assert profile.peer.name == "examplebot"
    assert profile.peer.display_name == "마메치"
    assert profile.peer.state_dir == Path("/home/example/.examplebot")
    assert profile.peer.launch_label == "local.examplebot"


def test_no_peer_block_means_none() -> None:
    data = {
        "name": "guchipachi",
        "primary_engine": {"type": "codex", "binary": "codex", "model": "gpt-5"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
    }
    assert Profile.from_dict(data).peer is None


def test_peer_defaults_work_root_to_the_shared_default() -> None:
    data = {
        "name": "guchipachi",
        "primary_engine": {"type": "codex", "binary": "codex", "model": "gpt-5"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "peer": {"name": "examplebot", "state_dir": "/home/example/.examplebot"},
    }
    peer = Profile.from_dict(data).peer
    assert peer is not None
    # display_name falls back to name; work_root falls back to the shared default
    assert peer.display_name == "examplebot"
    assert peer.work_root == default_work_root("examplebot")
    assert peer.launch_label == "local.examplebot"


def test_peer_requires_name_and_state_dir() -> None:
    import pytest

    from slack_cli_agent.core.errors import ConfigError

    base = {
        "name": "guchipachi",
        "primary_engine": {"type": "codex", "binary": "codex", "model": "gpt-5"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
    }
    with pytest.raises(ConfigError):
        Profile.from_dict({**base, "peer": {"name": "examplebot"}})  # no state_dir
    with pytest.raises(ConfigError):
        Profile.from_dict({**base, "peer": {"state_dir": "/x"}})  # no name


def test_section_renders_for_owner_in_dm() -> None:
    section = PeerRecoverySection(_peer())
    ctx = _ctx(TrustLevel.OWNER, dm=True)
    assert section.applies_to(ctx) is True
    text = section.render(ctx)
    # Names the peer and every place the model must look.
    assert "마메치" in text
    assert "/home/example/.examplebot" in text
    assert "/home/example/.examplebot/work" in text
    # Launch label drives both status and restart, with the per-role split.
    assert "local.examplebot" in text
    assert "kickstart" in text
    # pid files are the two service roles, not a single bot.pid.
    assert "ingress.pid" in text
    assert "worker.pid" in text
    # The guardrail: do not write to the peer except to revive it.
    assert "되살리" in text


def test_section_absent_without_peer() -> None:
    section = PeerRecoverySection(None)
    assert section.applies_to(_ctx(TrustLevel.OWNER, dm=True)) is False
    assert section.render(_ctx(TrustLevel.OWNER, dm=True)) == ""


def test_section_hidden_from_non_owner() -> None:
    section = PeerRecoverySection(_peer())
    # A general user must not learn how to reach into the peer's state dir.
    assert section.applies_to(_ctx(TrustLevel.GENERAL, dm=True)) is False
    # Owner but not in a DM / without granted authority: mechanism stays closed.
    owner_public = _ctx(TrustLevel.OWNER, dm=False)
    assert section.applies_to(owner_public) is False


def test_section_shown_to_owner_with_granted_authority() -> None:
    section = PeerRecoverySection(_peer())
    principal = Principal(user_id="U_OWNER", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
    ctx = CompositionContext(principal=principal, authority_granted=True)
    assert section.applies_to(ctx) is True


# The real peer runs under a single launch label, writes bot.pid and
# logs/stderr.log, and is relaunched with a custom script. The default sca layout
# (<label>.worker / <label>.ingress, worker.pid / ingress.pid) would point the
# model at labels and files that do not exist.


def _examplebot_layout_profile() -> Profile:
    data = {
        "name": "guchipachi",
        "primary_engine": {"type": "codex", "binary": "codex", "model": "gpt-5"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "peer": {
            "name": "examplebot",
            "display_name": "마메치",
            "state_dir": "/home/example/.examplebot",
            "launch_label": "com.example.examplebot",
            "services": [],
            "pid_files": ["bot.pid"],
            "log_files": ["logs/stderr.log"],
            "restart_command": "BOT_PROFILE=examplebot /home/example/examplebot-slack-bot/restart.sh",
        },
    }
    return Profile.from_dict(data)


def test_peer_layout_fields_parsed() -> None:
    peer = _examplebot_layout_profile().peer
    assert peer is not None
    assert peer.services == ()
    assert peer.pid_files == (Path("/home/example/.examplebot/bot.pid"),)
    assert peer.log_files == (Path("/home/example/.examplebot/logs/stderr.log"),)
    assert peer.restart_command.startswith("BOT_PROFILE=examplebot")


def test_single_label_peer_renders_its_own_layout() -> None:
    peer = _examplebot_layout_profile().peer
    text = PeerRecoverySection(peer).render(_ctx(TrustLevel.OWNER, dm=True))
    assert "gui/$(id -u)/com.example.examplebot " in text
    assert "com.example.examplebot.worker" not in text
    assert "com.example.examplebot.ingress" not in text
    assert "/home/example/.examplebot/bot.pid" in text
    assert "worker.pid" not in text
    assert "/home/example/.examplebot/logs/stderr.log" in text
    assert "BOT_PROFILE=examplebot /home/example/examplebot-slack-bot/restart.sh" in text
    assert "kickstart -k gui/$(id -u)/com.example.examplebot" in text


def test_default_layout_unchanged_for_sca_peer() -> None:
    data = {
        "name": "examplebot",
        "primary_engine": {"type": "claude", "binary": "claude", "model": "m"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "peer": {"name": "guchipachi", "state_dir": "/home/example/.guchipachi-sca",
                 "launch_label": "local.guchipachi"},
    }
    peer = Profile.from_dict(data).peer
    assert peer is not None
    assert peer.services == ("worker", "ingress")
    text = PeerRecoverySection(peer).render(_ctx(TrustLevel.OWNER, dm=True))
    assert "local.guchipachi.worker" in text
    assert "local.guchipachi.ingress" in text
    assert "/home/example/.guchipachi-sca/worker.pid" in text


def test_peer_layout_rejects_wrong_types() -> None:
    import pytest

    from slack_cli_agent.core.errors import ConfigError

    base = {
        "name": "guchipachi",
        "primary_engine": {"type": "codex", "binary": "codex", "model": "gpt-5"},
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
    }
    with pytest.raises(ConfigError):
        Profile.from_dict({**base, "peer": {"name": "m", "state_dir": "/x", "services": "worker"}})
    with pytest.raises(ConfigError):
        Profile.from_dict({**base, "peer": {"name": "m", "state_dir": "/x", "pid_files": "bot.pid"}})
