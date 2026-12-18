"""A delegated bot's reply gets execution tools only when the row is a reply whose
origin_ts is a post I handed to that bot. Accepting any ledger row would also
open the other bot's ordinary delegations.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from slack_cli_agent.auth.delegation import TTL_SEC, DelegationLedger, DelegationRecorder
from slack_cli_agent.auth.policy import AccessPolicy
from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.errors import ConfigError

ME = "U_MAME"
PEER = "U_GUCHI"
NOW = 1_800_000_000.0


def peer_row(**over: object) -> dict:
    base = {
        "channel": "C1", "thread_ts": "1.0", "origin_ts": "1.5", "message_ts": "2.0",
        "to": ME, "by": "guchi", "kind": "reply", "scope": "x",
        "created": NOW - 60, "expires": NOW - 60 + TTL_SEC,
    }
    base.update(over)
    return base


def own_row(**over: object) -> dict:
    base = {
        "channel": "C1", "thread_ts": "1.0", "origin_ts": "1.2", "message_ts": "1.5",
        "to": PEER, "by": "mame", "scope": "y",
        "created": NOW - 600, "expires": NOW - 600 + TTL_SEC,
    }
    base.update(over)
    return base


def ledger(tmp_path: Path, peer_rows: list, own_rows: list | None) -> DelegationLedger:
    peer = tmp_path / "peer.json"
    peer.write_text(json.dumps(peer_rows), encoding="utf-8")
    own = None
    if own_rows is not None:
        own = tmp_path / "own.json"
        own.write_text(json.dumps(own_rows), encoding="utf-8")
    return DelegationLedger(
        peer, self_user_id=lambda: ME, own_name="mame", delegator="guchi",
        clock=lambda: NOW, reply_origin=own,
    )


class TestReplyOnly:
    def test_finds_it_if_it_is_a_reply_to_a_post_i_handed_off(self, tmp_path: Path) -> None:
        assert ledger(tmp_path, [peer_row()], [own_row()]).lookup("C1", "2.0", from_user=PEER) is not None

    def test_does_not_accept_a_general_delegation_row_that_is_not_a_reply(self, tmp_path: Path) -> None:
        plain = peer_row()
        del plain["kind"]
        assert ledger(tmp_path, [plain], [own_row()]).lookup("C1", "2.0", from_user=PEER) is None

    def test_does_not_accept_an_origin_that_is_not_in_my_ledger(self, tmp_path: Path) -> None:
        assert ledger(tmp_path, [peer_row(origin_ts="9.9")], [own_row()]).lookup(
            "C1", "2.0", from_user=PEER) is None

    def test_does_not_accept_a_reply_to_a_post_handed_to_another_bot(self, tmp_path: Path) -> None:
        assert ledger(tmp_path, [peer_row()], [own_row(to="U_OTHER")]).lookup(
            "C1", "2.0", from_user=PEER) is None

    def test_another_by_row_in_my_ledger_is_not_grounds(self, tmp_path: Path) -> None:
        assert ledger(tmp_path, [peer_row()], [own_row(by="someone")]).lookup(
            "C1", "2.0", from_user=PEER) is None

    def test_unknown_requester_is_not_accepted(self, tmp_path: Path) -> None:
        assert ledger(tmp_path, [peer_row()], [own_row()]).lookup("C1", "2.0") is None

    def test_rows_without_kind_are_accepted_as_before_when_not_in_reply_mode(self, tmp_path: Path) -> None:
        plain = peer_row()
        del plain["kind"]
        assert ledger(tmp_path, [plain], None).lookup("C1", "2.0") is not None


    def test_a_reply_row_in_my_ledger_is_not_grounds(self, tmp_path: Path) -> None:
        mine = own_row(kind="reply")
        assert ledger(tmp_path, [peer_row()], [mine]).lookup("C1", "2.0", from_user=PEER) is None


class TestNoChain:

    def test_two_bots_do_not_open_each_other_with_a_reply_row(self, tmp_path: Path) -> None:
        mame_led = tmp_path / "mame.json"
        guchi_led = tmp_path / "guchi.json"
        mame_rec = DelegationRecorder(mame_led, delegator="mame", clock=lambda: NOW - 60)
        guchi_rec = DelegationRecorder(guchi_led, delegator="guchi", clock=lambda: NOW - 60)
        mame = DelegationLedger(
            guchi_led, self_user_id=lambda: ME, own_name="mame", delegator="guchi",
            clock=lambda: NOW, reply_origin=mame_led,
        )
        guchi = DelegationLedger(
            mame_led, self_user_id=lambda: PEER, own_name="guchi", delegator="mame",
            clock=lambda: NOW,
        )

        mame_rec.record("C1", "1.0", "1.2", ["1.5"], PEER)
        assert guchi.lookup("C1", "1.5", from_user=ME) is not None
        guchi_rec.record("C1", "1.0", "1.5", ["2.0"], ME, kind="reply")
        assert mame.lookup("C1", "2.0", from_user=PEER) is not None

        mame_rec.record("C1", "1.0", "2.0", ["3.0"], PEER, kind="reply")
        assert guchi.lookup("C1", "3.0", from_user=ME) is None
        guchi_rec.record("C1", "1.0", "3.0", ["4.0"], ME, kind="reply")
        assert mame.lookup("C1", "4.0", from_user=PEER) is None

    def test_a_reply_row_is_not_delegation_even_when_not_in_reply_mode(self, tmp_path: Path) -> None:
        assert ledger(tmp_path, [peer_row()], None).lookup("C1", "2.0") is None


PROFILE = {
    "name": "mame",
    "primary_engine": {"type": "claude", "binary": "claude", "model": "s"},
    "owner_user_id": "U_OWNER",
    "controller_user_ids": [PEER],
    "troubleshoot_channel": "C_T",
    "delegation_by": "guchi",
}


class TestProfile:
    def test_reply_mode_needs_my_record_ledger(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict({**PROFILE, "delegation_ledger": str(tmp_path / "p.json"),
                               "delegation_reply_only": True})

    def test_reads_the_reply_mode_value(self, tmp_path: Path) -> None:
        p = Profile.from_dict({**PROFILE, "delegation_ledger": str(tmp_path / "p.json"),
                               "delegation_record": str(tmp_path / "o.json"),
                               "delegation_reply_only": True})
        assert p.delegation_reply_only is True

    def test_default_is_not_reply_mode(self) -> None:
        assert Profile.from_dict(PROFILE).delegation_reply_only is False


class TestPolicy:
    def test_passes_requester_to_ledger_lookup(self, tmp_path: Path) -> None:
        (tmp_path / "c.json").write_text(json.dumps({"C1": {}}), encoding="utf-8")
        led = ledger(tmp_path, [peer_row()], [own_row()])
        pol = AccessPolicy(Profile.from_dict(PROFILE), ChannelRegistry(tmp_path / "c.json"), delegation=led)
        assert pol.principal_for("C1", PEER, message_ts="2.0").delegated is True


def test_application_passes_my_record_ledger_to_reply_mode(tmp_path: Path) -> None:
    from test_application import FakeSlackClient, write_profile

    from slack_cli_agent.core.application import Application

    peer = tmp_path / "peer.json"
    own = tmp_path / "own.json"
    peer.write_text(json.dumps([]), encoding="utf-8")
    profile = write_profile(
        tmp_path, delegation_ledger=str(peer), delegation_by="guchi",
        delegation_record=str(own), delegation_reply_only=True,
    )
    led = Application(profile, FakeSlackClient()).access_policy._delegation
    assert led is not None and led._reply_origin == own
