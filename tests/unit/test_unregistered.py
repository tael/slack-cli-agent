"""A non-owner calling or inviting the bot in an unregistered channel prompts the owner to register it."""

from __future__ import annotations

import json
from pathlib import Path

from slack_cli_agent.auth.policy import AccessPolicy
from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.access import RequestAccess, SelfMembership
from slack_cli_agent.core.unregistered import UnregisteredNoticeLog
from slack_cli_agent.observability.audit import BASELINE_KIND_VALUES, IncidentKind
from slack_cli_agent.observability.notices import NoticeCatalog

OWNER = "U_OWNER"
CONTROLLER = "U_CTRL"
BOT = "U_BOT"


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_profile(tmp_path: Path, owner: str = OWNER) -> Profile:
    return Profile.from_dict(
        {
            "name": "testbot",
            "display_name": "테스트봇",
            "owner_user_id": owner,
            "controller_user_ids": [CONTROLLER],
            "primary_engine": {"type": "claude", "binary": "claude", "model": "m"},
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
        }
    )


def make_access(
    tmp_path: Path,
    replies: list[tuple[str, str, str]],
    clock: Clock | None = None,
    owner: str = OWNER,
    registered: dict | None = None,
    dms: list[str] | None = None,
    permalink=None,
    audits: list[dict] | None = None,
) -> RequestAccess:
    profile = make_profile(tmp_path, owner)
    path = tmp_path / "channels.json"
    path.write_text(json.dumps(registered or {"CREG": {"name": "등록"}}), encoding="utf-8")
    channels = ChannelRegistry(path)

    def reply(channel: str, thread_ts: str, body: str) -> None:
        replies.append((channel, thread_ts, body))

    def notify(text: str) -> bool:
        assert dms is not None
        dms.append(text)
        return True

    return RequestAccess(
        policy=AccessPolicy(profile, channels),
        channels=channels,
        channel_name=lambda c: f"이름-{c}",
        notices=NoticeCatalog(),
        reply=reply,
        owner_user_id=owner,
        bot_name="테스트봇",
        membership=SelfMembership(lambda: BOT),
        notice_log=UnregisteredNoticeLog(tmp_path / "unreg.json", clock=clock or Clock()),
        notify_owner=notify if dms is not None else None,
        permalink=permalink,
        audit=(lambda kind, **f: audits.append({"kind": str(kind), **f})) if audits is not None else None,
    )


class TestOwnerCall:
    def test_a_mention_in_an_unregistered_channel_calls_the_owner_in_that_thread(self, tmp_path: Path) -> None:
        replies: list[tuple[str, str, str]] = []
        access = make_access(tmp_path, replies)

        access.call_owner("C1", "U1", "111.1", "mention")

        assert len(replies) == 1
        channel, thread_ts, body = replies[0]
        assert (channel, thread_ts) == ("C1", "111.1")
        assert f"<@{OWNER}>" in body
        assert "<@U1>님" in body
        assert "테스트봇" in body
        assert "담당자 <@U_OWNER>님이 이 채널에서" in body

    def test_same_channel_is_not_called_again_within_interval(self, tmp_path: Path) -> None:
        replies: list[tuple[str, str, str]] = []
        clock = Clock()
        access = make_access(tmp_path, replies, clock)

        access.call_owner("C1", "U1", "111.1", "mention")
        clock.now += 6 * 3600 - 1
        access.call_owner("C1", "U2", "111.2", "invite")
        assert len(replies) == 1

        clock.now += 1
        access.call_owner("C1", "U2", "111.3", "mention")
        assert len(replies) == 2

    def test_interval_is_counted_separately_per_channel(self, tmp_path: Path) -> None:
        replies: list[tuple[str, str, str]] = []
        access = make_access(tmp_path, replies)

        access.call_owner("C1", "U1", "1.0", "mention")
        access.call_owner("C2", "U1", "2.0", "mention")

        assert [r[0] for r in replies] == ["C1", "C2"]

    def test_interval_persists_across_restart(self, tmp_path: Path) -> None:
        replies: list[tuple[str, str, str]] = []
        clock = Clock()
        make_access(tmp_path, replies, clock).call_owner("C1", "U1", "1.0", "mention")
        make_access(tmp_path, replies, clock).call_owner("C1", "U1", "2.0", "mention")

        assert len(replies) == 1

    def test_does_not_call_registered_channels_and_dms(self, tmp_path: Path) -> None:
        replies: list[tuple[str, str, str]] = []
        access = make_access(tmp_path, replies)

        access.call_owner("CREG", "U1", "1.0", "mention")
        access.call_owner("D1", "U1", "1.0", "mention")
        access.call_owner("", "U1", "1.0", "mention")

        assert replies == []

    def test_does_not_call_owner_and_controller_themselves(self, tmp_path: Path) -> None:
        replies: list[tuple[str, str, str]] = []
        access = make_access(tmp_path, replies)

        access.call_owner("C1", OWNER, "1.0", "invite")
        access.call_owner("C2", CONTROLLER, "1.0", "mention")

        assert replies == []

    def test_does_not_call_without_owner(self, tmp_path: Path) -> None:
        replies: list[tuple[str, str, str]] = []
        access = make_access(tmp_path, replies, owner="")

        access.call_owner("C1", "U1", "1.0", "mention")

        assert replies == []

    def test_invite_guidance_names_the_inviter(self, tmp_path: Path) -> None:
        replies: list[tuple[str, str, str]] = []
        access = make_access(tmp_path, replies)

        access.call_owner("C1", "U9", "", "invite")

        channel, thread_ts, body = replies[0]
        assert (channel, thread_ts) == ("C1", "")
        assert "<@U9>님이" in body and "초대했지만" in body

    def test_unknown_inviter_is_written_as_someone(self, tmp_path: Path) -> None:
        replies: list[tuple[str, str, str]] = []
        access = make_access(tmp_path, replies)

        access.call_owner("C1", "", "", "invite")

        assert "누군가" in replies[0][2]

    def test_post_failure_raises_no_exception(self, tmp_path: Path) -> None:
        access = make_access(tmp_path, [])

        def broken(channel: str, thread_ts: str, body: str) -> None:
            raise RuntimeError("슬랙 장애")

        access._reply = broken
        access.call_owner("C1", "U1", "1.0", "mention")


class TestBotJoinNotice:
    def test_passes_inviter_when_bot_itself_invited(self, tmp_path: Path) -> None:
        access = make_access(tmp_path, [])
        event = {"subtype": "channel_join", "user": BOT, "inviter": "U9", "channel": "C3"}

        assert access.self_join(event) == ("C3", "U9")

    def test_another_persons_join_is_not_passed_on(self, tmp_path: Path) -> None:
        access = make_access(tmp_path, [])
        event = {"subtype": "channel_join", "user": "U7", "channel": "C3"}

        assert access.self_join(event) is None

    def test_does_not_pass_on_if_not_join_notification(self, tmp_path: Path) -> None:
        access = make_access(tmp_path, [])

        assert access.self_join({"user": BOT, "channel": "C3", "text": "안녕"}) is None


class TestRecordFile:
    def test_a_broken_record_is_treated_as_an_empty_record(self, tmp_path: Path) -> None:
        path = tmp_path / "unreg.json"
        path.write_text("{깨짐", encoding="utf-8")
        log = UnregisteredNoticeLog(path, clock=Clock())

        assert log.due("C1") is True
        assert log.due("C1") is False


class TestOwnerDirectMessage:
    """Slack does not notify a non-member mentioned in a private channel, so the
    in-channel call alone may never reach the owner."""

    def test_owner_private_conversation_also_announces_channel(self, tmp_path: Path) -> None:
        replies: list[tuple[str, str, str]] = []
        dms: list[str] = []
        access = make_access(tmp_path, replies, dms=dms)
        access.call_owner("CNEW", "U_X", "1.1", "mention")
        assert len(dms) == 1
        assert "<#CNEW>" in dms[0] and "<@U_X>" in dms[0] and "이름-CNEW" in dms[0]

    def test_invite_is_also_notified_by_private_conversation(self, tmp_path: Path) -> None:
        dms: list[str] = []
        access = make_access(tmp_path, [], dms=dms)
        access.call_owner("CNEW", "U_X", "", "invite")
        assert len(dms) == 1 and "초대" in dms[0]

    def test_within_the_interval_personal_conversation_is_not_sent_either(self, tmp_path: Path) -> None:
        dms: list[str] = []
        access = make_access(tmp_path, [], dms=dms)
        access.call_owner("CNEW", "U_X", "1.1", "mention")
        access.call_owner("CNEW", "U_X", "1.2", "mention")
        assert len(dms) == 1

    def test_private_conversation_is_sent_even_if_channel_post_fails(self, tmp_path: Path) -> None:
        dms: list[str] = []
        access = make_access(tmp_path, [], dms=dms)
        access._reply = lambda *a: (_ for _ in ()).throw(RuntimeError("not_in_channel"))
        access.call_owner("CNEW", "U_X", "1.1", "mention")
        assert len(dms) == 1


class TestOwnerDirectMessagePermalink:
    """The owner's DM carries a link to the thread where the bot was called, so
    the owner does not have to hunt for it."""

    def test_attaches_thread_link_to_private_conversation(self, tmp_path: Path) -> None:
        dms: list[str] = []
        asked: list[tuple[str, str]] = []

        def permalink(channel: str, ts: str) -> str:
            asked.append((channel, ts))
            return "https://x.slack.com/archives/CNEW/p11"

        access = make_access(tmp_path, [], dms=dms, permalink=permalink)
        access.call_owner("CNEW", "U_X", "1.1", "mention")
        assert asked == [("CNEW", "1.1")]
        assert "스레드 : https://x.slack.com/archives/CNEW/p11" in dms[0]

    def test_does_not_ask_for_link_without_thread(self, tmp_path: Path) -> None:
        dms: list[str] = []
        asked: list[tuple[str, str]] = []
        def permalink(channel: str, thread_ts: str) -> str:
            asked.append((channel, thread_ts))
            return "L"

        access = make_access(tmp_path, [], dms=dms, permalink=permalink)
        access.call_owner("CNEW", "U_X", "", "invite")
        assert asked == [] and "스레드 :" not in dms[0]

    def test_a_link_lookup_failure_still_sends_the_private_conversation(self, tmp_path: Path) -> None:
        dms: list[str] = []

        def broken(channel: str, ts: str) -> str:
            raise RuntimeError("슬랙 장애")

        access = make_access(tmp_path, [], dms=dms, permalink=broken)
        access.call_owner("CNEW", "U_X", "1.1", "mention")
        assert len(dms) == 1 and "스레드 :" not in dms[0]

    def test_an_empty_link_adds_no_line(self, tmp_path: Path) -> None:
        dms: list[str] = []
        access = make_access(tmp_path, [], dms=dms, permalink=lambda c, t: "")
        access.call_owner("CNEW", "U_X", "1.1", "mention")
        assert "스레드 :" not in dms[0]
        assert "\n\n" not in dms[0]


class TestPerPersonAttemptRecord:
    """Attempts are kept per person so the DM reply knows which channel is meant."""

    def test_records_attempts_per_human_with_channel_name(self, tmp_path: Path) -> None:
        access = make_access(tmp_path, [])
        access.call_owner("C1", "U1", "1.0", "mention")
        access.call_owner("C2", "U2", "2.0", "invite")

        data = json.loads((tmp_path / "unreg.json").read_text(encoding="utf-8"))
        assert [r["channel"] for r in data["attempts"]["U1"]] == ["C1"]
        assert data["attempts"]["U1"][0]["name"] == "이름-C1"
        assert data["attempts"]["U2"][0]["kind"] == "invite"
        assert set(data["notified"]) == {"C1", "C2"}

    def test_attempt_within_the_interval_is_also_recorded(self, tmp_path: Path) -> None:
        access = make_access(tmp_path, [])
        access.call_owner("C1", "U1", "1.0", "mention")
        access.call_owner("C1", "U2", "1.1", "mention")

        data = json.loads((tmp_path / "unreg.json").read_text(encoding="utf-8"))
        assert "U2" in data["attempts"]

    def test_same_channel_keeps_only_latest_attempt(self, tmp_path: Path) -> None:
        clock = Clock()
        access = make_access(tmp_path, [], clock)
        access.call_owner("C1", "U1", "1.0", "mention")
        clock.now += 60
        access.call_owner("C1", "U1", "1.1", "invite")

        rows = json.loads((tmp_path / "unreg.json").read_text(encoding="utf-8"))["attempts"]["U1"]
        assert [(r["channel"], r["kind"]) for r in rows] == [("C1", "invite")]

    def test_discards_attempt_older_than_three_days_and_attempts_beyond_ten(self, tmp_path: Path) -> None:
        clock = Clock()
        access = make_access(tmp_path, [], clock)
        access.call_owner("COLD", "U1", "0.1", "mention")
        clock.now += 3 * 86400
        for i in range(12):
            access.call_owner(f"C{i}", "U1", "1.0", "mention")

        rows = json.loads((tmp_path / "unreg.json").read_text(encoding="utf-8"))["attempts"]["U1"]
        assert [r["channel"] for r in rows] == [f"C{i}" for i in range(2, 12)]

    def test_does_not_erase_attempt_record_of_existing_file(self, tmp_path: Path) -> None:
        path = tmp_path / "unreg.json"
        path.write_text(json.dumps({"notified": {}, "attempts": {"U9": [
            {"channel": "C9", "name": "옛채널", "kind": "mention", "at": 999_000.0}]}}), encoding="utf-8")
        log = UnregisteredNoticeLog(path, clock=Clock())

        assert log.due("C1") is True
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["attempts"]["U9"][0]["channel"] == "C9"

    def test_builds_recent_channel_list_to_attach_to_dm_answer_generation(self, tmp_path: Path) -> None:
        access = make_access(tmp_path, [])
        access.call_owner("C1", "U1", "1.0", "mention")

        text = access.recent_unregistered_context("U1")
        assert text.startswith("<recent_channels>\n")
        assert "<#C1> 이름 이름-C1" in text and "멘션" in text
        assert text.endswith("</recent_channels>\n")
        assert access.recent_unregistered_context("U_NONE") == ""
        assert access.recent_unregistered_context("") == ""

    def test_removes_channel_registered_in_the_meantime_from_list(self, tmp_path: Path) -> None:
        access = make_access(tmp_path, [])
        access.call_owner("C1", "U1", "1.0", "mention")
        access._channels.register("C1", "이름-C1")

        assert access.recent_unregistered_context("U1") == ""

    def test_drops_attempt_older_than_three_days_from_list(self, tmp_path: Path) -> None:
        clock = Clock()
        access = make_access(tmp_path, [], clock)
        access.call_owner("C1", "U1", "1.0", "mention")
        clock.now += 3 * 86400

        assert access.recent_unregistered_context("U1") == ""


class TestAttemptAuditRecord:
    def test_records_attempt_kind_and_whether_called_in_audit(self, tmp_path: Path) -> None:
        audits: list[dict] = []
        access = make_access(tmp_path, [], audits=audits)
        access.call_owner("C1", "U1", "1.0", "mention")
        access.call_owner("C1", "U2", "1.1", "invite")

        assert audits == [
            {"kind": "unregistered_mention", "channel": "C1", "user": "U1", "notified": True},
            {"kind": "unregistered_invite", "channel": "C1", "user": "U2", "notified": False},
        ]

    def test_an_attempt_by_a_registered_channel_and_the_owner_is_not_audited(self, tmp_path: Path) -> None:
        audits: list[dict] = []
        access = make_access(tmp_path, [], audits=audits)
        access.call_owner("CREG", "U1", "1.0", "mention")
        access.call_owner("C1", OWNER, "1.0", "mention")
        access.call_owner("D1", "U1", "1.0", "mention")

        assert audits == []

    def test_audit_failure_does_not_block_guidance(self, tmp_path: Path) -> None:
        replies: list[tuple[str, str, str]] = []
        access = make_access(tmp_path, replies, audits=[])
        access._audit = lambda kind, **f: (_ for _ in ()).throw(RuntimeError("db"))
        access.call_owner("C1", "U1", "1.0", "mention")

        assert len(replies) == 1

    def test_attempt_kind_is_excluded_from_incident_count(self) -> None:
        assert IncidentKind.UNREGISTERED_MENTION.value == "unregistered_mention"
        assert IncidentKind.UNREGISTERED_INVITE.value == "unregistered_invite"
        assert {"unregistered_mention", "unregistered_invite"} <= BASELINE_KIND_VALUES


class TestTrustedDelegateAccess:
    def _access(self, tmp_path: Path, listed: str) -> RequestAccess:
        access = make_access(tmp_path, [])
        profile = Profile.from_dict(
            {
                "name": "testbot",
                "display_name": "테스트봇",
                "owner_user_id": OWNER,
                "trusted_delegate_bots": [listed],
                "primary_engine": {"type": "claude", "binary": "claude", "model": "m"},
                "troubleshoot_channel": "C1",
                "state_dir": str(tmp_path / "state"),
            }
        )
        access._policy = AccessPolicy(profile, access._channels)
        return access

    def test_bot_id_and_user_id_registration_give_the_same_answer(self, tmp_path: Path) -> None:
        by_bot_id = self._access(tmp_path, "B_DELEGATE")
        by_user_id = self._access(tmp_path, "U_DELEGATE")
        for channel in ("CUNREG", "D123"):
            assert by_bot_id.allows(channel, "U_DELEGATE", "B_DELEGATE")
            assert by_user_id.allows(channel, "U_DELEGATE", "B_DELEGATE")

    def test_unlisted_bot_is_refused(self, tmp_path: Path) -> None:
        access = self._access(tmp_path, "B_DELEGATE")
        assert not access.allows("CUNREG", "U_OTHER", "B_OTHER")
        assert not access.allows("CUNREG", "U_DELEGATE")
