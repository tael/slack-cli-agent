"""Checks that owner_only_channels declarations match actual members.

Sole-owner membership is a point-in-time fact: once someone is invited the
channel is no longer owner-only, yet slow-request reports still go there.
"""

from __future__ import annotations

import logging

import pytest

from slack_cli_agent.slack.owner_only_audit import (
    OwnerOnlyChannelAudit,
    OwnerOnlyFinding,
)

OWNER = "U-소유자"


def _is_bot(user_id: str) -> bool:
    return user_id.startswith("B")


class TestFindings:
    def _audit(self, member: dict[str, list[str]], channels: tuple[str, ...] = ("C1",)) -> OwnerOnlyChannelAudit:
        def lookup(channel: str) -> list[str]:
            if channel not in member:
                raise RuntimeError("채널을 못 읽는다")
            return member[channel]

        return OwnerOnlyChannelAudit(
            channels=channels, owner_user_id=OWNER, list_members=lookup, is_bot=_is_bot,
        )

    def test_no_finding_with_only_owner_and_bot(self) -> None:
        assert self._audit({"C1": [OWNER, "B봇1", "B봇2"]}).findings() == []

    def test_controller_is_insider_too_so_not_counted_as_leak(self) -> None:
        audit = OwnerOnlyChannelAudit(
            channels=("C1",), owner_user_id=OWNER,
            controller_user_ids=("U-마메치",),
            list_members=lambda channel: [OWNER, "B봇1", "U-마메치"],
            is_bot=_is_bot,
        )
        assert audit.findings() == []

    def test_person_other_than_controller_still_counted_as_leak(self) -> None:
        audit = OwnerOnlyChannelAudit(
            channels=("C1",), owner_user_id=OWNER,
            controller_user_ids=("U-마메치",),
            list_members=lambda channel: [OWNER, "U-마메치", "U-남"],
            is_bot=_is_bot,
        )
        assert audit.findings() == [OwnerOnlyFinding(channel="C1", outsiders=("U-남",), error="")]

    def test_if_there_is_another_person_that_person_is_returned(self) -> None:
        opinion = self._audit({"C1": [OWNER, "B봇1", "U-남"]}).findings()
        assert opinion == [OwnerOnlyFinding(channel="C1", outsiders=("U-남",), error="")]

    def test_multiple_people_are_output_sorted(self) -> None:
        opinion = self._audit({"C1": [OWNER, "U-나", "U-가"]}).findings()
        assert opinion[0].outsiders == ("U-가", "U-나")

    def test_a_lookup_failure_is_not_a_violation(self) -> None:
        opinion = self._audit({}).findings()
        assert len(opinion) == 1
        assert opinion[0].outsiders == ()
        assert opinion[0].error

    def test_one_channel_failure_does_not_block_the_remaining_lookups(self) -> None:
        opinion = self._audit({"C2": [OWNER, "U-남"]}, channels=("C1", "C2")).findings()
        assert [(f.channel, bool(f.error)) for f in opinion] == [("C1", True), ("C2", False)]

    def test_empty_declaration_looks_up_nothing(self) -> None:
        lookup_details: list[str] = []

        def lookup(channel: str) -> list[str]:
            lookup_details.append(channel)
            return []

        audit = OwnerOnlyChannelAudit(
            channels=(), owner_user_id=OWNER, list_members=lookup, is_bot=_is_bot,
        )
        assert audit.findings() == []
        assert lookup_details == []


class TestNotification:
    def _audit(self, member: dict[str, list[str]], notify: object = None) -> OwnerOnlyChannelAudit:
        return OwnerOnlyChannelAudit(
            channels=("C1",), owner_user_id=OWNER,
            list_members=lambda channel: member[channel], is_bot=_is_bot,
            notify=notify,  # type: ignore[arg-type]
        )

    def test_notifies_owner_when_violation_found(self) -> None:
        sent_item: list[str] = []
        self._audit({"C1": [OWNER, "U-남"]}, notify=sent_item.append).check()
        assert len(sent_item) == 1
        assert "C1" in sent_item[0] and "U-남" in sent_item[0]

    def test_same_state_continuing_does_not_notify_again(self) -> None:
        sent_item: list[str] = []
        audit = self._audit({"C1": [OWNER, "U-남"]}, notify=sent_item.append)
        audit.check()
        audit.check()
        assert len(sent_item) == 1

    def test_notifies_again_if_state_changes(self) -> None:
        sent_item: list[str] = []
        member = {"C1": [OWNER, "U-남"]}
        audit = self._audit(member, notify=sent_item.append)
        audit.check()
        member["C1"] = [OWNER, "U-남", "U-또다른"]
        audit.check()
        assert len(sent_item) == 2

    def test_also_notifies_when_it_is_resolved(self) -> None:
        sent_item: list[str] = []
        member = {"C1": [OWNER, "U-남"]}
        audit = self._audit(member, notify=sent_item.append)
        audit.check()
        member["C1"] = [OWNER]
        audit.check()
        assert len(sent_item) == 2
        assert "해소" in sent_item[1]

    def test_notification_path_absent_still_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING):
            self._audit({"C1": [OWNER, "U-남"]}).check()
        record = [r.getMessage() for r in caplog.records]
        assert any("C1" in m for m in record)

    def test_writes_channel_and_user_as_name_id(self) -> None:
        sent_item: list[str] = []
        audit = OwnerOnlyChannelAudit(
            channels=("C1",), owner_user_id=OWNER,
            list_members=lambda channel: [OWNER, "U-남", "U-모름"], is_bot=_is_bot,
            notify=sent_item.append,
            user_name=lambda u: {"U-남": "홍길동"}.get(u, ""),
            channel_name=lambda c: "agent-admin",
        )
        audit.check()
        assert "agent-admin(C1)" in sent_item[0]
        assert "홍길동(U-남)" in sent_item[0]
        assert "이름 미확인(U-모름)" in sent_item[0]

    def test_notification_goes_out_even_if_name_lookup_fails(self) -> None:
        def failure(_: str) -> str:
            raise RuntimeError("x")
        sent_item: list[str] = []
        audit = OwnerOnlyChannelAudit(
            channels=("C1",), owner_user_id=OWNER,
            list_members=lambda channel: [OWNER, "U-남"], is_bot=_is_bot,
            notify=sent_item.append, user_name=failure, channel_name=failure,
        )
        audit.check()
        assert "이름 미확인(U-남)" in sent_item[0]
