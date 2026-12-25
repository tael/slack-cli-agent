"""LateAddendumChecker / ThreadConsumption unit tests."""

from __future__ import annotations

from identity_support import fake_identity
from pipeline_support import swap
from slack_replies_support import ThreadRepliesClient

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.observability.notices import NoticeCatalog
from slack_cli_agent.slack.history import HistoryReader
from slack_cli_agent.slack.history_port import SlackHistoryPort
from slack_cli_agent.slack.late_addendum import (
    LateAddendumChecker,
    ThreadConsumption,
    late_addendum_prompt,
)


class FakeHistory:
    def __init__(self, thread_msgs=None, channel_msgs=None):
        self.thread_msgs = thread_msgs if thread_msgs is not None else []
        self.channel_msgs = channel_msgs if channel_msgs is not None else []
        self.read_history_calls = []
        self.read_thread_calls = []

    def read_history(self, channel, oldest, limit):
        self.read_history_calls.append((channel, oldest, limit))
        return self.channel_msgs

    def read_thread(self, channel, thread_ts, limit, oldest=None):
        self.read_thread_calls.append((channel, thread_ts, limit))
        return self.thread_msgs

    def read_full_thread(self, channel, thread_ts, page_size):
        return self.read_thread(channel, thread_ts, page_size)


def make_checker(history, owner_user_id="", owner_display_name=""):
    return LateAddendumChecker(
        history=history,
        notices=NoticeCatalog(),
        name_resolver=lambda user_id: f"이름({user_id})",
        settings=RuntimeSettings(),
        owner_user_id=owner_user_id,
        owner_display_name=owner_display_name,
        identity=fake_identity(),
        bot_display_name="시험봇",
    )


class TestThreadConsumption:
    def test_only_the_marked_messages_are_covered(self):
        c = ThreadConsumption()
        c.mark("C1", ("101.000001", "103.000001"))
        assert c.covers("C1", "101.000001")
        assert c.covers("C1", "103.000001")
        assert not c.covers("C1", "102.000001")

    def test_channels_are_independent(self):
        c = ThreadConsumption()
        c.mark("C1", ("100.0",))
        assert not c.covers("C2", "100.0")

    def test_a_blank_ts_is_never_covered(self):
        c = ThreadConsumption()
        c.mark("C1", ("",))
        assert not c.covers("C1", "")
        assert not c.covers("C1", None)


class TestLateAddendumCheckerNoNewMessages:
    def test_no_messages_returns_empty(self):
        history = FakeHistory(thread_msgs=[])
        checker = make_checker(history)
        addendum, absorbed = checker.check("C1", "T1", "100.0", scope="thread")
        assert addendum == ""
        assert absorbed == ()

    def test_only_old_messages_returns_empty(self):
        history = FakeHistory(thread_msgs=[
            {"ts": "50.0", "user": "U1", "text": "그 전 말"},
        ])
        checker = make_checker(history)
        addendum, absorbed = checker.check("C1", "T1", "100.0", scope="thread")
        assert addendum == ""
        assert absorbed == ()

    def test_history_unavailable_returns_empty(self):
        class UnavailableHistory:
            def read_history(self, channel, oldest, limit):
                return None

            def read_thread(self, channel, thread_ts, limit):
                return []

        checker = make_checker(UnavailableHistory())
        addendum, absorbed = checker.check("C1", "T1", "100.0", scope="channel")
        assert addendum == ""
        assert absorbed == ()


class TestLateAddendumCheckerNewMessages:
    def test_new_message_after_ts_is_captured(self):
        history = FakeHistory(thread_msgs=[
            {"ts": "100.0", "user": "U1", "text": "원래 물음"},
            {"ts": "150.5", "user": "U2", "text": "그 사이 새로 단 말"},
        ])
        checker = make_checker(history)
        addendum, absorbed = checker.check("C1", "T1", "100.0", scope="thread")
        assert "그 사이 새로 단 말" in addendum
        assert "원래 물음" not in addendum
        assert absorbed == ("150.5",)

    def test_multiple_new_messages_all_captured_in_order(self):
        history = FakeHistory(thread_msgs=[
            {"ts": "100.0", "user": "U1", "text": "원래 물음"},
            {"ts": "110.0", "user": "U2", "text": "첫 번째 추가"},
            {"ts": "120.0", "user": "U3", "text": "두 번째 추가"},
        ])
        checker = make_checker(history)
        addendum, absorbed = checker.check("C1", "T1", "100.0", scope="thread")
        assert addendum.index("첫 번째 추가") < addendum.index("두 번째 추가")
        assert absorbed == ("110.0", "120.0")

    def test_addendum_speech_with_file_attached_is_also_reflected(self):
        history = FakeHistory(thread_msgs=[
            {"ts": "100.0", "user": "U1", "text": "원래 물음"},
            {"ts": "150.5", "user": "U2", "subtype": "file_share", "text": "이 그림도 같이 봐줘"},
        ])
        checker = make_checker(history)
        addendum, _ = checker.check("C1", "T1", "100.0", scope="thread")
        assert "이 그림도 같이 봐줘" in addendum

    def test_a_message_whose_file_was_not_read_is_left_to_its_own_turn(self):
        history = FakeHistory(thread_msgs=[
            {"ts": "150.5", "user": "U2", "subtype": "file_share", "text": "이 그림도 봐줘", "files": [{"id": "F1"}]},
            {"ts": "151.5", "user": "U2", "subtype": "file_share", "text": "", "files": [{"id": "F2"}]},
            {"ts": "152.5", "user": "U2", "text": "급합니다"},
        ])
        addendum, absorbed = make_checker(history).check("C1", "T1", "100.0", scope="thread")
        assert "이 그림도 봐줘" in addendum
        assert absorbed == ("152.5",)

    def test_channel_join_notification_is_not_reflected(self):
        history = FakeHistory(thread_msgs=[
            {"ts": "100.0", "user": "U1", "text": "원래 물음"},
            {"ts": "150.5", "user": "U2", "subtype": "channel_join", "text": "들어왔습니다"},
        ])
        checker = make_checker(history)
        addendum, _ = checker.check("C1", "T1", "100.0", scope="thread")
        assert addendum == ""

    def test_bot_messages_are_skipped(self):
        history = FakeHistory(thread_msgs=[
            {"ts": "110.0", "bot_id": "B1", "text": "봇이 남긴 말"},
        ])
        checker = make_checker(history)
        addendum, absorbed = checker.check("C1", "T1", "100.0", scope="thread")
        assert addendum == ""
        assert absorbed == ()

    def test_subtype_messages_are_skipped(self):
        history = FakeHistory(thread_msgs=[
            {"ts": "110.0", "subtype": "channel_join", "user": "U1", "text": "들어옴"},
        ])
        checker = make_checker(history)
        addendum, absorbed = checker.check("C1", "T1", "100.0", scope="thread")
        assert addendum == ""
        assert absorbed == ()

    def test_notice_messages_are_skipped(self):
        notices = NoticeCatalog()
        notice_text = notices.render("busy")
        history = FakeHistory(thread_msgs=[
            {"ts": "110.0", "user": "U1", "text": notice_text},
        ])
        checker = LateAddendumChecker(
            history=history,
            notices=notices,
            name_resolver=lambda user_id: user_id,
            settings=RuntimeSettings(),
            identity=fake_identity(),
            bot_display_name="시험봇",
        )
        addendum, absorbed = checker.check("C1", "T1", "100.0", scope="thread")
        assert addendum == ""
        assert absorbed == ()

    def test_blank_text_is_skipped(self):
        history = FakeHistory(thread_msgs=[
            {"ts": "110.0", "user": "U1", "text": "   "},
        ])
        checker = make_checker(history)
        addendum, absorbed = checker.check("C1", "T1", "100.0", scope="thread")
        assert addendum == ""
        assert absorbed == ()

    def test_owner_display_name_used_for_owner(self):
        history = FakeHistory(thread_msgs=[
            {"ts": "110.0", "user": "UOWNER", "text": "주인이 남긴 말"},
        ])
        checker = make_checker(
            history, owner_user_id="UOWNER", owner_display_name="홍길동"
        )
        addendum, _ = checker.check("C1", "T1", "100.0", scope="thread")
        assert "홍길동" in addendum

    def test_channel_scope_uses_read_history_port(self):
        history = FakeHistory(channel_msgs=[
            {"ts": "150.0", "user": "U1", "text": "채널에 새로 단 말"},
        ])
        checker = make_checker(history)
        addendum, absorbed = checker.check("C1", "T1", "100.0", scope="channel")
        assert "채널에 새로 단 말" in addendum
        assert absorbed == ("150.0",)
        assert history.read_history_calls
        called_channel, called_oldest, called_limit = history.read_history_calls[0]
        assert called_channel == "C1"
        assert called_oldest == 100.0
        assert called_limit == 40

    def test_channel_history_newest_first_is_read_in_time_order(self):
        history = FakeHistory(channel_msgs=[
            {"ts": "103.0", "user": "U1", "text": "셋째 말"},
            {"ts": "102.0", "user": "U1", "text": "둘째 말"},
            {"ts": "101.0", "user": "U1", "text": "첫째 말"},
        ])
        addendum, absorbed = make_checker(history).check("C1", "", "100.0", scope="channel")
        assert addendum.index("첫째 말") < addendum.index("둘째 말") < addendum.index("셋째 말")
        assert absorbed == ("101.0", "102.0", "103.0")

    def test_message_after_the_request_is_found_in_a_thread_longer_than_one_read(self) -> None:
        thread = [{"ts": f"{1700000000 + i}.000100", "user": "U1", "text": f"앞선 말 {i}"} for i in range(59)]
        request_ts = thread[-1]["ts"]
        thread.append({"ts": "1700000100.000100", "user": "U2", "text": "올리기 전에 단 말"})
        client = ThreadRepliesClient(thread)
        reader = HistoryReader(client, RuntimeSettings(), clock=lambda: 0.0, sleep=lambda _s: None)
        checker = make_checker(SlackHistoryPort(reader, client))
        addendum, absorbed = checker.check("C1", thread[0]["ts"], request_ts, scope="thread")
        assert "올리기 전에 단 말" in addendum
        assert "앞선 말" not in addendum
        assert absorbed == ("1700000100.000100",)

    def test_thread_scope_uses_read_thread_port(self):
        history = FakeHistory(thread_msgs=[])
        checker = make_checker(history)
        checker.check("C1", "T1", "100.0", scope="thread")
        assert history.read_thread_calls
        called_channel, called_thread_ts, called_limit = history.read_thread_calls[0]
        assert called_channel == "C1"
        assert called_thread_ts == "T1"
        assert called_limit == 40


class TestLateAddendumPrompt:
    def test_prompt_contains_addendum_text(self):
        prompt = late_addendum_prompt("[10:00:00 누군가]\n새로 물은 말")
        assert "새로 물은 말" in prompt

    def test_prompt_states_not_yet_posted(self):
        prompt = late_addendum_prompt("아무 내용")
        assert "아직" in prompt and ("올리지 않았" in prompt or "슬랙" in prompt)

    def test_prompt_instructs_to_keep_prior_answer_content(self):
        prompt = late_addendum_prompt("아무 내용")
        assert "빠짐없이" in prompt or "그대로 다시" in prompt


class TestSpeakerRecordedCorrectlyEvenWhenBotWordsArrive:
    """Does not rely on bot messages never arriving here.

    `MessageKind.is_human` filters them out today. If that premise changed, this bot's speech would be logged as an
    unnamed bot, and that error stays hidden until someone looks at the screen. Taking the identity makes it right
    regardless of the premise.
    """

    def test_this_bots_speech_is_written_under_this_bots_name(self) -> None:
        checker = make_checker(FakeHistory(thread_msgs=[]))
        assert checker._speaker.speaker_of({"bot_id": "B_BOT"}) == "시험봇"

    def test_another_bots_words_are_written_as_another_bot(self) -> None:
        checker = make_checker(FakeHistory(thread_msgs=[]))
        written_item = checker._speaker.speaker_of({"bot_id": "B_OTHER", "bot_profile": {"name": "잠만보"}})
        assert written_item == "잠만보 (다른 봇)"


ROUTING = {
    "always": ["slack"],
    "groups": {
        "cal": {"when": ["캘린더"], "servers": ["calendar"]},
        "web": {"when": ["스샷"], "servers": ["browser"]},
    },
    "fallback": "always",
}


class TestLateWordMcpReselection:
    def _run(self, routing, addendum="그리고 캘린더 스샷"):
        from pipeline_builders import FakeLateAddendum, build_pipeline, make_ctx, ok_response

        pipeline, parts = build_pipeline(
            responses=[ok_response("첫 답"), ok_response("반영한 답")],
            late_addendum=FakeLateAddendum(addendum, "1700000009.000000"),
        )
        swap(pipeline, mcp_routing=routing)
        pipeline.handle(make_ctx(user="UOWNER", text="월-금 휴가 처리 (캘린더) 해줘"))
        return parts

    def test_attaches_the_server_chosen_by_the_appended_words_to_the_re_execution(self) -> None:
        first, rerun = self._run(ROUTING)["runner"].calls
        assert first.mcp_selection == frozenset({"slack", "calendar"})
        assert rerun.mcp_selection == frozenset({"slack", "calendar", "browser"})

    def test_leaves_the_widened_selection_in_the_session(self) -> None:
        from slack_cli_agent.core.mcp_routing import decode_servers

        sessions = self._run(ROUTING)["sessions"]
        record = next(iter(sessions._store._data.values()))
        assert decode_servers(record.mcp_servers) == frozenset({"slack", "calendar", "browser"})

    def test_unselected_config_stays_none(self) -> None:
        first, rerun = self._run(None)["runner"].calls
        assert first.mcp_selection is None and rerun.mcp_selection is None
