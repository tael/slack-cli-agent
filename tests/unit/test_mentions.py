"""Rendering mentions for the transcript: a bare <@U...> leaves the model unable to tell who
is who, and it once swapped speaker and addressee because of it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from identity_support import fake_identity

from slack_cli_agent.slack.mentions import SelfMentionStripper
from slack_cli_agent.slack.names import UserGroupNameResolver


def name_tag(table: dict[str, str]):
    return lambda user_id: table.get(user_id, "")


class TestGroupNameResolver:
    class stub:
        def __init__(self, groups: list[dict[str, Any]]) -> None:
            self.groups = groups
            self.call = 0

        def usergroups_list(self) -> dict[str, Any]:
            self.call += 1
            return {"usergroups": self.groups}

    def test_prefers_the_handle(self) -> None:
        client = self.stub([{"id": "S1", "handle": "data", "name": "데이터팀"}])
        assert UserGroupNameResolver(client).resolve("S1") == "data"

    def test_uses_the_name_when_there_is_no_handle(self) -> None:
        client = self.stub([{"id": "S1", "name": "데이터팀"}])
        assert UserGroupNameResolver(client).resolve("S1") == "데이터팀"

    def test_looks_up_only_once(self) -> None:
        """Group membership rarely changes."""
        client = self.stub([{"id": "S1", "handle": "data"}])
        resolver = UserGroupNameResolver(client)
        resolver.resolve("S1")
        resolver.resolve("S1")
        resolver.resolve("S2")
        assert client.call == 1

    def test_a_failed_lookup_gives_a_blank_value(self) -> None:
        class raising_stub:
            def usergroups_list(self) -> dict[str, Any]:
                raise RuntimeError("scope 없음")

        assert UserGroupNameResolver(raising_stub()).resolve("S1") == ""


class Test_transcript_keeps_body_and_writes_direction_in_header:
    """Rewriting the body to plain names made the model copy them into its answer, where Slack
    does not link them, so the person called never got notified. Direction goes in the line head.
    """

    class stub_client:
        def __init__(self, messages: list[dict[str, Any]]) -> None:
            self._messages = messages

        def conversations_replies(self, **_: Any) -> dict[str, Any]:
            return {"messages": self._messages}

    def transcript(self, text: str, **kwargs: Any) -> str:
        from identity_support import fake_identity

        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.observability.notices import NoticeCatalog
        from slack_cli_agent.slack.transcript import TranscriptBuilder

        client = self.stub_client([{"ts": "1700000000.000001", "user": "U1", "text": text}])
        builder = TranscriptBuilder(
            client, RuntimeSettings(), NoticeCatalog(),
            name_resolver=name_tag({"U1": "김철수", "U2": "임꺽정"}),
            identity=fake_identity(), bot_display_name="테스트봇",
            **kwargs,
        )
        return builder.thread_transcript("C1", "1700000000.000001", before_ts=None)

    def test_body_is_slack_original_text_as_is(self) -> None:
        body = self.transcript("<@U2> 어제 그거 봤어?")
        assert "<@U2> 어제 그거 봤어?" in body

    def test_writes_caller_at_line_head(self) -> None:
        body = self.transcript("<@U2> 어제 그거 봤어?")
        assert "김철수 <@U1> -> 임꺽정]" in body

    def test_nobody_addressed_writes_only_the_speaker(self) -> None:
        body = self.transcript("혼잣말")
        assert "->" not in body
        assert "김철수 <@U1>]" in body

    def test_also_writes_in_header_who_called_the_group(self) -> None:
        body = self.transcript("<!subteam^S1> 확인 부탁", group_resolver=lambda gid: "데이터팀")
        assert "김철수 <@U1> -> @데이터팀 그룹]" in body
        assert "<!subteam^S1> 확인 부탁" in body

    def test_a_broadcast_mention_is_also_written_in_the_head(self) -> None:
        body = self.transcript("<!here> 잠깐만")
        assert "김철수 <@U1> -> 이 자리 모두]" in body


class Test_group_lookup_failure_handling:
    """A failed group lookup must neither be cached forever nor retried on every message."""

    class stub:
        def __init__(self, *responses: Any) -> None:
            self.responses = list(responses)
            self.call = 0

        def usergroups_list(self) -> Any:
            self.call += 1
            answer = self.responses[min(self.call - 1, len(self.responses) - 1)]
            if isinstance(answer, Exception):
                raise answer
            return answer

    def test_ok_false_response_is_not_hardened_into_success(self) -> None:
        client = self.stub(
            {"ok": False, "error": "missing_scope"},
            {"ok": True, "usergroups": [{"id": "S1", "handle": "data"}]},
        )
        clock = [0.0]
        resolver = UserGroupNameResolver(client, retry_interval_sec=10.0, clock=lambda: clock[0])
        assert resolver.resolve("S1") == ""
        clock[0] = 20.0
        assert resolver.resolve("S1") == "data"

    def test_no_call_again_within_interval_after_failure(self) -> None:
        client = self.stub(RuntimeError("missing_scope"))
        clock = [0.0]
        resolver = UserGroupNameResolver(client, retry_interval_sec=10.0, clock=lambda: clock[0])
        resolver.resolve("S1")
        clock[0] = 5.0
        resolver.resolve("S1")
        resolver.resolve("S2")
        assert client.call == 1

    def test_after_the_interval_it_calls_again(self) -> None:
        """A scope granted later takes effect without a restart."""
        client = self.stub(RuntimeError("missing_scope"))
        clock = [0.0]
        resolver = UserGroupNameResolver(client, retry_interval_sec=10.0, clock=lambda: clock[0])
        resolver.resolve("S1")
        clock[0] = 11.0
        resolver.resolve("S1")
        assert client.call == 2


class TestAnnouncementJudgedByOriginal:
    def test_a_notice_phrase_containing_a_mention_is_also_filtered_out(self) -> None:
        """Substituting first stops the notice text from matching, so it leaks into the transcript."""
        from identity_support import fake_identity

        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.observability.notices import NoticeCatalog
        from slack_cli_agent.slack.transcript import TranscriptBuilder

        announcement = "<@U1> 님 답이 늦었어요."
        client = Test_transcript_keeps_body_and_writes_direction_in_header.stub_client(
            [{"ts": "1700000000.000001", "user": "U1", "text": announcement}]
        )
        builder = TranscriptBuilder(
            client, RuntimeSettings(), NoticeCatalog({"늦음": announcement}),
            name_resolver=name_tag({"U1": "김철수"}),
            identity=fake_identity(), bot_display_name="테스트봇",
        )
        assert builder.thread_transcript("C1", "1700000000.000001", before_ts=None) == ""


class TestExtraMessageAlsoSameFormatAsTranscript:
    """Different notation in the transcript and the addendum makes the model see two people."""

    def test_body_is_original_text_and_direction_is_in_header(self) -> None:
        from identity_support import fake_identity

        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.observability.notices import NoticeCatalog
        from slack_cli_agent.slack.late_addendum import LateAddendumChecker

        class stub_record:
            def read_thread(
                self, channel: str, thread_ts: str, limit: int, oldest: float | None = None
            ) -> list[Mapping[str, Any]]:
                return [{"ts": "1700000002.000001", "user": "U2", "text": "<@U1> 이것도 봐줘"}]

            def read_history(
                self, channel: str, oldest: float, limit: int
            ) -> list[Mapping[str, Any]] | None:
                return []

            def read_full_thread(
                self, channel: str, thread_ts: str, page_size: int
            ) -> list[Mapping[str, Any]] | None:
                return self.read_thread(channel, thread_ts, page_size)

        checker = LateAddendumChecker(
            stub_record(), NoticeCatalog(), name_tag({"U1": "김철수", "U2": "임꺽정"}),
            RuntimeSettings(), identity=fake_identity(), bot_display_name="테스트봇",
        )
        body, _ = checker.check("C1", "1700000000.000001", "1700000001.000001")
        assert "임꺽정 <@U2> -> 김철수]" in body
        assert "<@U1> 이것도 봐줘" in body


class TestSecondReviewFindings:
    def test_attaches_an_at_sign_only_once_even_when_the_resolved_name_has_one(self) -> None:
        from slack_cli_agent.slack.mentions import CalledNames

        viewing = CalledNames(name_tag({}), group_resolver=lambda gid: "@data")
        assert viewing.called_in("<!subteam^S1> 확인") == ("@data 그룹",)

    def test_group_created_after_startup_is_looked_up_again_after_interval(self) -> None:
        """One success used to stop all later lookups, leaving a new group raw forever."""
        client = Test_group_lookup_failure_handling.stub(
            {"usergroups": [{"id": "S1", "handle": "data"}]},
            {"usergroups": [{"id": "S1", "handle": "data"}, {"id": "S2", "handle": "ops"}]},
        )
        clock = [0.0]
        resolver = UserGroupNameResolver(client, retry_interval_sec=10.0, clock=lambda: clock[0])
        assert resolver.resolve("S1") == "data"
        assert resolver.resolve("S2") == ""
        clock[0] = 20.0
        assert resolver.resolve("S2") == "ops"

    def test_asking_for_a_known_group_does_not_look_up_again(self) -> None:
        client = Test_group_lookup_failure_handling.stub({"usergroups": [{"id": "S1", "handle": "data"}]})
        clock = [0.0]
        resolver = UserGroupNameResolver(client, retry_interval_sec=10.0, clock=lambda: clock[0])
        resolver.resolve("S1")
        clock[0] = 20.0
        resolver.resolve("S1")
        assert client.call == 1

    def test_no_response_is_seen_as_failure(self) -> None:
        client = Test_group_lookup_failure_handling.stub(None, {"usergroups": [{"id": "S1", "handle": "data"}]})
        clock = [0.0]
        resolver = UserGroupNameResolver(client, retry_interval_sec=10.0, clock=lambda: clock[0])
        assert resolver.resolve("S1") == ""
        clock[0] = 20.0
        assert resolver.resolve("S1") == "data"

    def test_additional_message_also_uses_group_resolver(self) -> None:
        from identity_support import fake_identity

        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.observability.notices import NoticeCatalog
        from slack_cli_agent.slack.late_addendum import LateAddendumChecker

        class stub_record:
            def read_thread(
                self, channel: str, thread_ts: str, limit: int, oldest: float | None = None
            ) -> list[Mapping[str, Any]]:
                return [{"ts": "1700000002.000001", "user": "U2", "text": "<!subteam^S1> 봐줘"}]

            def read_history(
                self, channel: str, oldest: float, limit: int
            ) -> list[Mapping[str, Any]] | None:
                return []

            def read_full_thread(
                self, channel: str, thread_ts: str, page_size: int
            ) -> list[Mapping[str, Any]] | None:
                return self.read_thread(channel, thread_ts, page_size)

        checker = LateAddendumChecker(
            stub_record(), NoticeCatalog(), name_tag({"U2": "임꺽정"}),
            RuntimeSettings(), identity=fake_identity(), bot_display_name="테스트봇",
            group_resolver=lambda gid: "데이터팀",
        )
        body, _ = checker.check("C1", "1700000000.000001", "1700000001.000001")
        assert "임꺽정 <@U2> -> @데이터팀 그룹]" in body
        assert "<!subteam^S1> 봐줘" in body


class TestOnlyOwnMentionRemoved:
    """Stripping every mention from the incoming body loses who was called."""

    def _eraser(self, user_id: str = "U_BOT") -> SelfMentionStripper:
        return SelfMentionStripper(fake_identity(user_id=user_id))

    def test_removes_bot_own_mention(self) -> None:
        assert self._eraser().remove_self("<@U_BOT> 배포 상태 알려줘") == "배포 상태 알려줘"

    def test_also_clears_form_with_pipe_attached(self) -> None:
        assert self._eraser().remove_self("<@U_BOT|신지> 확인") == "확인"

    def test_keeps_someone_elses_mention(self) -> None:
        assert self._eraser().remove_self("<@U_BOT> <@U9> 에게 물어봐") == "<@U9> 에게 물어봐"

    def test_a_self_mention_inside_a_sentence_is_also_erased(self) -> None:
        """Two spaces are left behind: collapsing them would change indentation inside code blocks."""
        assert self._eraser().remove_self("아까 <@U_BOT> 가 말한 것") == "아까  가 말한 것"

    def test_removes_only_leading_mention_when_identity_unknown(self) -> None:
        """Admin commands match on this body, so a leading mention breaks every command, while
        stripping the later ones would again lose who was called.
        """
        eraser = SelfMentionStripper(fake_identity(user_id=""))
        assert eraser.remove_self("<@U_BOT> <@U9> !ping") == "<@U9> !ping"

    def test_leaves_group_mention_alone_when_identity_unknown(self) -> None:
        eraser = SelfMentionStripper(fake_identity(user_id=""))
        assert eraser.remove_self("<!subteam^S1> 봐줘") == "<!subteam^S1> 봐줘"

    def test_request_does_not_break_even_if_identity_lookup_blows_up(self) -> None:
        class raising_identity:
            @property
            def user_id(self) -> str:
                raise RuntimeError("조회 실패")

        assert SelfMentionStripper(raising_identity()).remove_self("<@U_BOT> !ping") == "!ping"


class TestCollectingMentionedPeople:
    """Built instead of rewriting the body: a rewritten name gets copied into the answer, where
    Slack will not link it and the person called never hears about it.
    """

    def collector(self, **kwargs: Any):
        from slack_cli_agent.slack.mentions import CalledNames

        return CalledNames(name_tag({"U1": "김철수", "U2": "임꺽정"}), **kwargs)

    def test_collects_names_from_user_mentions(self) -> None:
        assert self.collector().called_in("<@U2> 어제 그거 봤어?") == ("임꺽정",)

    def test_same_human_is_never_counted_a_second_time(self) -> None:
        assert self.collector().called_in("<@U2> <@U2> 봐줘") == ("임꺽정",)

    def test_collects_in_order_of_appearance(self) -> None:
        assert self.collector().called_in("<@U2> 와 <@U1>") == ("임꺽정", "김철수")

    def test_an_unresolved_user_is_not_included(self) -> None:
        """Without a name there is no direction to state."""
        assert self.collector().called_in("<@U9> 봐줘") == ()

    def test_group_gets_group_display_mark(self) -> None:
        collection = self.collector(group_resolver=lambda gid: "데이터팀")
        assert collection.called_in("<!subteam^S1> 확인 부탁") == ("@데이터팀 그룹",)

    def test_does_not_insert_without_group_resolver(self) -> None:
        assert self.collector().called_in("<!subteam^S1> 확인") == ()

    def test_calling_here_and_everyone_is_also_counted(self) -> None:
        assert self.collector().called_in("<!here> 잠깐만") == ("이 자리 모두",)

    def test_calls_to_the_whole_channel_are_counted_too(self) -> None:
        assert self.collector().called_in("<!channel> 공지") == ("채널 모두",)

    def test_places_user_before_group(self) -> None:
        collection = self.collector(group_resolver=lambda gid: "데이터팀")
        assert collection.called_in("<!subteam^S1> 와 <@U1>") == ("김철수", "@데이터팀 그룹")

    def test_blank_value_if_no_caller(self) -> None:
        assert self.collector().called_in("그냥 혼잣말") == ()

    def test_a_blown_up_lookup_does_not_break_the_request(self) -> None:
        def raised(user_id: str) -> str:
            raise RuntimeError("슬랙 오류")

        from slack_cli_agent.slack.mentions import CalledNames

        assert CalledNames(raised).called_in("<@U1> 봐줘") == ()


class TestGuidanceAndTranscriptFormatsMatch:
    """The prompt text already described this format; only the builder lagged, so the model was
    told to look for an arrow that was not there.
    """

    def guidance_text(self) -> str:
        from pathlib import Path

        import slack_cli_agent

        path = Path(slack_cli_agent.__file__).parent / "assets" / "prompts" / "direction_note.md"
        return path.read_text(encoding="utf-8")

    def test_transcript_actually_emits_the_arrow_the_guidance_text_mentions(self) -> None:
        assert "[시각 화자 -> 수신자]" in self.guidance_text()
        body = Test_transcript_keeps_body_and_writes_direction_in_header().transcript("<@U2> 봐줘")
        assert " -> " in body.splitlines()[0]

    def test_notation_guidance_text_asks_for_remains_in_body(self) -> None:
        """The prompt tells the model to reuse the <@...> notation, so the body must still have it."""
        assert "대화록에 있는 <@사용자ID> 표기를 쓴다" in self.guidance_text()
        body = Test_transcript_keeps_body_and_writes_direction_in_header().transcript("<@U2> 봐줘")
        assert "<@U2>" in body

    def test_guidance_text_does_not_ask_for_a_mention_that_the_guard_removes(self) -> None:
        """HumanMentionGuard turns a person's mention into a name, so the prompt must not
        ask for one."""
        text = self.guidance_text()
        assert "사람을 가리킬 때는 멘션하지 않고 이름을 쓴다" in text
        assert "사용자를 호출할 때" not in text


class TestDedupByTargetNotByName:
    """Users are counted by ID and broadcasts by keyword: counting by name would merge two
    different people who share a display name.
    """

    def collector(self, table: dict[str, str], **kwargs: Any):
        from slack_cli_agent.slack.mentions import CalledNames

        return CalledNames(name_tag(table), **kwargs)

    def test_counts_both_different_people_with_same_name(self) -> None:
        collection = self.collector({"U1": "김민수", "U2": "김민수"})
        assert collection.called_in("<@U1> <@U2> 봐줘") == ("김민수", "김민수")

    def test_channel_and_whole_are_counted_separately(self) -> None:
        collection = self.collector({})
        assert collection.called_in("<!channel> <!everyone>") == ("채널 모두", "채널 모두")

    def test_writing_same_broadcast_twice_counts_once(self) -> None:
        collection = self.collector({})
        assert collection.called_in("<!here> <!here>") == ("이 자리 모두",)

    def test_writing_same_group_twice_counts_once(self) -> None:
        collection = self.collector({}, group_resolver=lambda gid: "데이터팀")
        assert collection.called_in("<!subteam^S1> <!subteam^S1>") == ("@데이터팀 그룹",)


class TestUsesAttachedNotationWhenGroupLookupFails:
    """On lookup failure fall back to the handle carried in the mention; a missing name must not
    throw away the direction entirely.
    """

    def collector(self, **kwargs: Any):
        from slack_cli_agent.slack.mentions import CalledNames

        return CalledNames(name_tag({}), **kwargs)

    def test_uses_the_attached_handle_when_there_is_no_resolver(self) -> None:
        assert self.collector().called_in("<!subteam^S1|@ops> 봐줘") == ("@ops 그룹",)

    def test_uses_the_attached_handle_even_when_resolution_fails(self) -> None:
        collection = self.collector(group_resolver=lambda gid: "")
        assert collection.called_in("<!subteam^S1|@ops> 봐줘") == ("@ops 그룹",)

    def test_does_not_insert_if_no_attached_notation_either(self) -> None:
        assert self.collector().called_in("<!subteam^S1> 봐줘") == ()
