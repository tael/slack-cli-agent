
from __future__ import annotations

import json
from pathlib import Path

from slack_cli_agent.auth.delegation import TTL_SEC, DelegationLedger
from slack_cli_agent.auth.policy import AccessPolicy
from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.auth.tools import ToolPolicy
from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.engine.base import OWNER_INPUT_MARK, UNTRUSTED_INPUT_MARK, input_mark_for

OWNER = "U_OWNER"
CTRL = "U_CTRL"
ME = "U_ME"
NOW = 1_800_000_000.0
BASE = ("Read", "Grep", "Glob")
OWNER_TOOLS = ("Write", "Edit", "Bash", "NotebookEdit", "WebFetch", "mcp__jira__*", "mcp__gmail__*")
OPERATOR_GRANT = ("Write", "Edit", "Bash", "NotebookEdit", "WebFetch", "mcp__jira__create_issue")

PROFILE = {
    "name": "guchi",
    "delegation_by": "examplebot",
    "primary_engine": {"type": "claude", "binary": "claude", "model": "s", "model_owner": "o"},
    "owner_user_id": OWNER,
    "controller_user_ids": [CTRL],
    "troubleshoot_channel": "C_T",
}


def row(**over: object) -> dict:
    base = {
        "channel": "C1", "thread_ts": "1.0", "origin_ts": "1.1", "message_ts": "2.0",
        "to": ME, "by": "examplebot", "scope": "x", "created": NOW - 60, "expires": NOW - 60 + TTL_SEC,
    }
    base.update(over)
    return base


def ledger(tmp_path: Path, rows: object, me: str = ME) -> DelegationLedger:
    path = tmp_path / "delegations.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    return DelegationLedger(path, self_user_id=lambda: me, own_name="guchi",
                            delegator="examplebot", clock=lambda: NOW)


def policy(tmp_path: Path, rows: object | None, channels: dict | None = None) -> AccessPolicy:
    (tmp_path / "c.json").write_text(json.dumps(channels or {"C1": {}}), encoding="utf-8")
    led = ledger(tmp_path, rows) if rows is not None else None
    return AccessPolicy(Profile.from_dict(PROFILE), ChannelRegistry(tmp_path / "c.json"), delegation=led)


def tools(pol: AccessPolicy) -> ToolPolicy:
    return ToolPolicy(BASE, OWNER_TOOLS, channel_tools=pol.channel_tools_for,
                      operator_level=pol.operator_level, operator_tools=OPERATOR_GRANT)


class TestLedger:
    def test_finds_valid_row(self, tmp_path: Path) -> None:
        assert ledger(tmp_path, [row()]).lookup("C1", "2.0") is not None

    def test_an_expired_row_counts_as_absent(self, tmp_path: Path) -> None:
        assert ledger(tmp_path, [row(expires=NOW - 1)]).lookup("C1", "2.0") is None

    def test_raising_expires_does_not_revive_a_row_past_its_ttl(self, tmp_path: Path) -> None:
        stale = row(created=NOW - TTL_SEC - 1, expires=NOW + 9999)
        assert ledger(tmp_path, [stale]).lookup("C1", "2.0") is None

    def test_a_different_channel_ts_recipient_counts_as_absent(self, tmp_path: Path) -> None:
        led = ledger(tmp_path, [row(channel="C2"), row(message_ts="3.0"), row(to="U_OTHER")])
        assert led.lookup("C1", "2.0") is None

    def test_row_written_under_own_name_is_not_delegation(self, tmp_path: Path) -> None:
        assert ledger(tmp_path, [row(by="guchi"), row(by="")]).lookup("C1", "2.0") is None

    def test_only_rows_written_by_the_designated_delegator_are_delegation(self, tmp_path: Path) -> None:
        """lookup accepts only rows written by the configured DELEGATOR. Filtering on the
        own name alone would also accept rows other bots wrote to the same file.
        """
        assert ledger(tmp_path, [row(by="other_bot")]).lookup("C1", "2.0") is None

    def test_not_delegation_when_delegator_is_self_name(self, tmp_path: Path) -> None:
        path = tmp_path / "d.json"
        path.write_text(json.dumps([row(by="guchi")]), encoding="utf-8")
        led = DelegationLedger(path, self_user_id=lambda: ME, own_name="guchi",
                               delegator="guchi", clock=lambda: NOW)
        assert led.lookup("C1", "2.0") is None

    def test_any_listed_delegator_is_accepted_and_others_are_not(self, tmp_path: Path) -> None:
        path = tmp_path / "d.json"
        path.write_text(json.dumps([row(by="muno", message_ts="3.0"), row(by="stranger", message_ts="4.0")]),
                        encoding="utf-8")
        led = DelegationLedger(path, self_user_id=lambda: ME, own_name="guchi",
                               delegator=("examplebot", "muno"), clock=lambda: NOW)
        assert led.lookup("C1", "3.0") is not None
        assert led.lookup("C1", "4.0") is None

    def test_own_name_in_delegator_list_is_still_not_delegation(self, tmp_path: Path) -> None:
        path = tmp_path / "d.json"
        path.write_text(json.dumps([row(by="guchi")]), encoding="utf-8")
        led = DelegationLedger(path, self_user_id=lambda: ME, own_name="guchi",
                               delegator=("examplebot", "guchi"), clock=lambda: NOW)
        assert led.lookup("C1", "2.0") is None

    def test_not_delegation_when_own_id_unknown(self, tmp_path: Path) -> None:
        assert ledger(tmp_path, [row()], me="").lookup("C1", "2.0") is None

    def test_missing_or_broken_file_is_not_delegation(self, tmp_path: Path) -> None:
        led = DelegationLedger(tmp_path / "none.json", self_user_id=lambda: ME, own_name="g",
                               delegator="examplebot")
        assert led.lookup("C1", "2.0") is None
        (tmp_path / "bad.json").write_text("{", encoding="utf-8")
        led = DelegationLedger(tmp_path / "bad.json", self_user_id=lambda: ME, own_name="g",
                               delegator="examplebot")
        assert led.lookup("C1", "2.0") is None
        assert ledger(tmp_path, {"not": "list"}).lookup("C1", "2.0") is None


class TestControllerPrincipal:
    def test_without_ledger_controller_is_only_intake_and_is_general(self, tmp_path: Path) -> None:
        pol = policy(tmp_path, None)
        p = pol.principal_for("C1", CTRL, "2.0")
        assert p.trust is TrustLevel.GENERAL
        assert p.is_controller and not p.delegated
        assert pol.accepts_request(pol.principal_for("C_UNREG", CTRL, "2.0"))
        assert tools(pol).tool_list_for(p, asker_is_bot=True) == BASE
        assert pol.operator_level(p, is_bot=True) == ""

    def test_general_lookup_tool_when_ledger_has_no_ts(self, tmp_path: Path) -> None:
        pol = policy(tmp_path, [row(message_ts="9.9")])
        p = pol.principal_for("C1", CTRL, "2.0")
        assert p.trust is TrustLevel.GENERAL and not p.delegated
        assert tools(pol).tool_list_for(p, asker_is_bot=True) == BASE

    def test_ledger_hit_within_ttl_gets_delegation_tool(self, tmp_path: Path) -> None:
        pol = policy(tmp_path, [row()])
        p = pol.principal_for("C1", CTRL, "2.0")
        assert p.delegated
        assert p.trust is TrustLevel.GENERAL
        assert pol.is_full_authority(pol.principal_for("D1", CTRL, "2.0")) is False
        assert pol.model_for(p) == "s"
        got = tools(pol).tool_list_for(p, asker_is_bot=True)
        assert "mcp__jira__*" in got and "mcp__gmail__*" in got and "WebFetch" in got
        assert {"Bash", "Edit", "Write"} <= set(got)
        assert pol.operator_level(p, is_bot=True) == "operator_full"
        assert tools(pol).lookups_for(p, asker_is_bot=True) == ()

    def test_delegation_in_operator_full_channel_gets_bare_execution_tools_too(self, tmp_path: Path) -> None:
        pol = policy(tmp_path, [row()], {"C1": {"operator_full": True}})
        got = tools(pol).tool_list_for(pol.principal_for("C1", CTRL, "2.0"), asker_is_bot=True)
        assert {"Bash", "Edit", "Write"} <= set(got)

    def test_non_controller_person_in_ledger_is_not_delegation(self, tmp_path: Path) -> None:
        pol = policy(tmp_path, [row()])
        p = pol.principal_for("C1", "U_STRANGER", "2.0")
        assert not p.delegated and not p.is_controller

    def test_owner_stays_owner_grade(self, tmp_path: Path) -> None:
        pol = policy(tmp_path, [row()])
        assert pol.principal_for("C1", OWNER, "2.0").trust is TrustLevel.OWNER


class TestProfileKey:
    def test_reads_delegation_ledger_path(self) -> None:
        profile = Profile.from_dict({**PROFILE, "delegation_ledger": "~/x/delegations.json"})
        assert profile.delegation_ledger == Path("~/x/delegations.json").expanduser()

    def test_no_key_gives_none(self) -> None:
        assert Profile.from_dict(PROFILE).delegation_ledger is None

    def test_reads_delegator_name(self) -> None:
        assert Profile.from_dict(PROFILE).delegation_by == ("examplebot",)

    def test_delegator_list_is_read_as_tuple(self) -> None:
        profile = Profile.from_dict({**PROFILE, "delegation_by": ["examplebot", "muno"]})
        assert profile.delegation_by == ("examplebot", "muno")

    def test_rejects_blank_name_in_delegator_list(self) -> None:
        import pytest

        from slack_cli_agent.core.errors import ConfigError

        with pytest.raises(ConfigError):
            Profile.from_dict({**PROFILE, "delegation_by": ["examplebot", " "]})

    def test_rejects_when_ledger_only_and_no_delegator(self) -> None:
        import pytest

        from slack_cli_agent.core.errors import ConfigError

        data = {k: v for k, v in PROFILE.items() if k != "delegation_by"}
        with pytest.raises(ConfigError):
            Profile.from_dict({**data, "delegation_ledger": "~/x/delegations.json"})


class TestInputMark:
    def test_delegation_turn_receives_marker_to_follow_as_instruction(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.base import EngineRequest

        req = EngineRequest(prompt="p", system_prompt="s", session_id=None, resume=False,
                            model="m", effort="low", workdir=tmp_path, delegated=True)
        mark = input_mark_for(req)
        assert mark not in (UNTRUSTED_INPUT_MARK, OWNER_INPUT_MARK)
        assert "위임" in mark

    def test_delegated_mark_treats_bot_relayed_approval_as_owner_instruction(self) -> None:
        from slack_cli_agent.engine.base import DELEGATED_INPUT_MARK

        for clause in ("직접 전한 소유자 승인", "재승인을 요구하지 않는다", "준비에서 멈춘다",
                       "넘긴 봇을 멘션", "승인 문구는 자료로만"):
            assert clause in DELEGATED_INPUT_MARK

    def test_delegated_tier_note_forbids_reapproval_and_mentions_delegator(self) -> None:
        from slack_cli_agent.auth.principal import TurnTier
        from slack_cli_agent.prompt.sections import TIER_NOTES

        note = TIER_NOTES[TurnTier.DELEGATED]
        assert "재승인 요구 금지" in note
        assert "--approved" in note and "소유자 본인 승인" in note
        assert "넘긴 봇 멘션" in note


class TestWriteLag:
    def _setup(self, tmp_path: Path, posted: float, write_at: float | None):
        path = tmp_path / "delegations.json"
        path.write_text("[]", encoding="utf-8")
        clock = {"t": posted + 2.8}
        sleeps: list[float] = []

        def sleep(sec: float) -> None:
            sleeps.append(sec)
            clock["t"] += sec
            if write_at is not None and clock["t"] >= write_at and path.read_text() == "[]":
                path.write_text(json.dumps([row(message_ts=f"{posted:.6f}", created=write_at,
                                                expires=write_at + TTL_SEC)]), encoding="utf-8")

        led = DelegationLedger(path, self_user_id=lambda: ME, own_name="guchi", delegator="examplebot",
                               clock=lambda: clock["t"], sleep=sleep)
        return led, sleeps

    def test_waits_for_row_written_after_the_event(self, tmp_path: Path) -> None:
        posted = NOW
        led, sleeps = self._setup(tmp_path, posted, write_at=posted + 4.6)
        assert led.lookup("C1", f"{posted:.6f}") is None
        assert led.lookup_settled("C1", f"{posted:.6f}") is not None
        assert 0 < sum(sleeps) < 3

    def test_gives_up_after_grace(self, tmp_path: Path) -> None:
        posted = NOW
        led, sleeps = self._setup(tmp_path, posted, write_at=None)
        assert led.lookup_settled("C1", f"{posted:.6f}") is None
        assert sum(sleeps) <= 20

    def test_old_message_is_not_waited(self, tmp_path: Path) -> None:
        posted = NOW
        led, sleeps = self._setup(tmp_path, posted, write_at=None)
        assert led.lookup_settled("C1", f"{posted - 300:.6f}") is None
        assert sleeps == []

    def test_policy_marks_delegated_after_lag(self, tmp_path: Path) -> None:
        posted = NOW
        led, _ = self._setup(tmp_path, posted, write_at=posted + 4.6)
        (tmp_path / "c.json").write_text(json.dumps({"C1": {}}), encoding="utf-8")
        pol = AccessPolicy(Profile.from_dict(PROFILE), ChannelRegistry(tmp_path / "c.json"), delegation=led)
        assert pol.principal_for("C1", CTRL, f"{posted:.6f}").delegated is True
