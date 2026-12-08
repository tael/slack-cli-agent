"""Thread participant extraction.

Picks out who spoke and who was pulled in by mention.
"""

from __future__ import annotations

from typing import Any

from slack_cli_agent.slack.participants import ThreadParticipants


class FakeHistory:
    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self.messages = messages
        self.calls: list[tuple[str, str]] = []

    def read_thread(self, channel: str, thread_ts: str, limit: int) -> list[dict[str, Any]]:
        self.calls.append((channel, thread_ts))
        return self.messages


def names(user_id: str) -> str:
    return {"U1": "말한사람", "U2": "불린사람"}.get(user_id, "")


def group_names(group_id: str) -> str:
    return {"S1": "개발팀"}.get(group_id, "")


class TestGroupMention:
    """A group mention becomes one line without expanding members.

    Expanding would let one large group fill the list and multiply name lookups.
    """

    def test_puts_group_mentions_on_one_line(self) -> None:
        history = FakeHistory([{"user": "U1", "text": "<!subteam^S1|@개발팀> 봐 주십시오"}])
        people = ThreadParticipants(
            history, names, bot_user_id="UBOT", group_resolver=group_names,
        ).of("C1", "1.0")
        assert people == (("말한사람", "<@U1>"), ("개발팀", "<!subteam^S1>"))

    def test_same_group_is_not_added_twice(self) -> None:
        history = FakeHistory([
            {"user": "U1", "text": "<!subteam^S1>"},
            {"user": "U1", "text": "<!subteam^S1|@개발팀>"},
        ])
        people = ThreadParticipants(
            history, names, bot_user_id="UBOT", group_resolver=group_names,
        ).of("C1", "1.0")
        assert [mention for _, mention in people] == ["<@U1>", "<!subteam^S1>"]

    def test_does_not_leave_handle_slot_blank_when_name_not_found(self) -> None:
        history = FakeHistory([{"user": "U1", "text": "<!subteam^S9>"}])
        people = ThreadParticipants(
            history, names, bot_user_id="UBOT", group_resolver=group_names,
        ).of("C1", "1.0")
        assert people[-1][1] == "<!subteam^S9>"
        assert people[-1][0]

    def test_does_not_put_in_the_group_when_there_is_no_resolver(self) -> None:
        history = FakeHistory([{"user": "U1", "text": "<!subteam^S1>"}])
        people = ThreadParticipants(history, names, bot_user_id="UBOT").of("C1", "1.0")
        assert people == (("말한사람", "<@U1>"),)


class TestThreadParticipants:
    def test_both_the_speaker_and_the_mentioned_are_counted(self) -> None:
        history = FakeHistory([{"user": "U1", "text": "<@U2> 봐 주십시오"}])
        people = ThreadParticipants(history, names, bot_user_id="UBOT").of("C1", "1.0")
        assert people == (("말한사람", "<@U1>"), ("불린사람", "<@U2>"))

    def test_same_human_is_not_counted_twice(self) -> None:
        history = FakeHistory([
            {"user": "U1", "text": "<@U2>"},
            {"user": "U2", "text": "<@U1>"},
        ])
        people = ThreadParticipants(history, names, bot_user_id="UBOT").of("C1", "1.0")
        assert [mention for _, mention in people] == ["<@U1>", "<@U2>"]

    def test_does_not_include_bot_itself(self) -> None:
        history = FakeHistory([{"user": "U1", "text": "<@UBOT> 안녕"}])
        people = ThreadParticipants(history, names, bot_user_id="UBOT").of("C1", "1.0")
        assert people == (("말한사람", "<@U1>"),)

    def test_does_not_include_sender_of_words_sent_by_bot(self) -> None:
        """A bot message's user is not a person.

        Mentions are still counted: when a bot calls a person, that person gets a
        notification and is watching the thread.
        """
        history = FakeHistory([{"user": "UOTHERBOT", "bot_id": "B1", "text": "<@U2>"}])
        people = ThreadParticipants(history, names, bot_user_id="UBOT").of("C1", "1.0")
        assert people == (("불린사람", "<@U2>"),)

    def test_writes_that_way_when_name_unknown(self) -> None:
        history = FakeHistory([{"user": "U9", "text": ""}])
        people = ThreadParticipants(history, names, bot_user_id="UBOT").of("C1", "1.0")
        assert people == (("이름 모르는 사람", "<@U9>"),)

    def test_a_dm_channel_is_not_read(self) -> None:
        history = FakeHistory([{"user": "U1", "text": ""}])
        people = ThreadParticipants(history, names, bot_user_id="UBOT").of("D1", "1.0")
        assert people == ()
        assert history.calls == []
