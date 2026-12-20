
from __future__ import annotations

import pytest

from slack_cli_agent.prompt.linked_threads import LinkedThreadNote
from slack_cli_agent.slack.linked_threads import LinkedThread, LinkedThreadReader
from slack_cli_agent.slack.permalinks import SlackLink, parse_slack_links
from slack_cli_agent.slack.transcript import TranscriptRead

MSG = "https://example.slack.com/archives/C0EXAMPLE01/p1788253544408049"
REPLY = (
    "https://example.slack.com/archives/C0EXAMPLE01/p1788253599111222"
    "?thread_ts=1788253544.408049&cid=C0EXAMPLE01"
)


class TestLinkParsing:
    def test_permalink_is_split_into_channel_and_clock_time(self):
        assert parse_slack_links(f"이것 봐 {MSG} 어때") == (
            SlackLink(channel="C0EXAMPLE01", ts="1788253544.408049", thread_ts="1788253544.408049"),
        )

    def test_a_reply_link_uses_the_thread_ts_query_as_the_parent(self):
        link = parse_slack_links(REPLY)[0]
        assert link.ts == "1788253599.111222"
        assert link.thread_ts == "1788253544.408049"

    def test_link_to_same_thread_is_emitted_once(self):
        assert len(parse_slack_links(f"{MSG}\n{REPLY}")) == 1

    def test_without_a_link_the_result_is_empty(self):
        assert parse_slack_links("링크 없는 본문") == ()
        assert parse_slack_links(None) == ()

    def test_reads_dm_and_private_channel_links_too(self):
        text = "https://example.slack.com/archives/D0EXAMPLE1/p1788253544408049"
        assert parse_slack_links(text)[0].channel == "D0EXAMPLE1"


class recording_stub:
    """A channel missing from bodies imitates a failed lookup; an empty string imitates
    a successful lookup with no message to carry."""

    def __init__(self, bodies: dict[str, str]) -> None:
        self.bodies = bodies
        self.calls: list[tuple[str, str]] = []

    def read_thread(self, channel: str, thread_ts: str, before_ts: object = None) -> TranscriptRead:
        self.calls.append((channel, thread_ts))
        if channel not in self.bodies:
            return TranscriptRead(body="", read_ok=False)
        return TranscriptRead(body=self.bodies[channel], read_ok=True)


def make_reader(bodies: dict[str, str], *, max_links: int = 3) -> tuple[LinkedThreadReader, recording_stub]:
    transcript = recording_stub(bodies)
    reader = LinkedThreadReader(
        transcript=transcript,
        channel_name=lambda channel: {"C0EXAMPLE01": "테스트"}.get(channel, ""),
        max_links=max_links,
    )
    return reader, transcript


class TestLinkedThreadReading:
    def test_emits_thread_read_with_channel_name(self):
        reader, _ = make_reader({"C0EXAMPLE01": "[10:00 홍길동]\n안녕"})
        assert reader.of(MSG, self_channel="C099") == (
            LinkedThread(name="테스트", body="[10:00 홍길동]\n안녕", read_ok=True),
        )

    def test_when_it_cannot_be_read_it_remains_as_a_read_failure(self):
        reader, _ = make_reader({})
        assert reader.of(MSG, self_channel="C099") == (
            LinkedThread(name="테스트", body="", read_ok=False),
        )

    def test_a_successful_lookup_with_no_message_to_move_is_not_a_failure(self):
        reader, _ = make_reader({"C0EXAMPLE01": ""})
        assert reader.of(MSG, self_channel="C099") == (
            LinkedThread(name="테스트", body="", read_ok=True),
        )

    def test_uses_channel_id_when_name_unknown(self):
        reader, _ = make_reader({"D0EXAMPLE1": "본문"})
        text = "https://example.slack.com/archives/D0EXAMPLE1/p1788253544408049"
        assert reader.of(text, self_channel="C099")[0].name == "D0EXAMPLE1"

    def test_a_link_pointing_to_the_current_conversation_itself_is_skipped(self):
        reader, transcript = make_reader({"C0EXAMPLE01": "본문"})
        assert reader.of(MSG, self_channel="C0EXAMPLE01") == ()
        assert transcript.calls == []

    def test_a_link_into_this_thread_is_skipped(self):
        reader, transcript = make_reader({"C0EXAMPLE01": "본문"})
        assert reader.of(MSG, self_channel="C0EXAMPLE01", self_thread="1788253544.408049") == ()
        assert transcript.calls == []

    def test_a_top_level_message_of_the_same_channel_is_read(self):
        """A link to a top-level message of the asker's own channel, posted from
        another thread, must not be skipped as "this conversation": skipping it
        left the bot answering that it could not open the link."""
        reader, transcript = make_reader({"C0EXAMPLE01": "요점 정리해 줘"})
        assert reader.of(MSG, self_channel="C0EXAMPLE01", self_thread="1788250000.000001") == (
            LinkedThread(name="테스트", body="요점 정리해 줘", read_ok=True),
        )
        assert transcript.calls == [("C0EXAMPLE01", "1788253544.408049")]

    def test_a_reply_link_inside_this_thread_is_skipped(self):
        reader, transcript = make_reader({"C0EXAMPLE01": "본문"})
        reply = MSG.replace("p1788253544408049", "p1788253599000001") + "?thread_ts=1788253544.408049"
        assert reader.of(reply, self_channel="C0EXAMPLE01", self_thread="1788253544.408049") == ()
        assert transcript.calls == []

    def test_a_link_to_another_channel_is_read_regardless_of_this_thread(self):
        reader, transcript = make_reader({"C0EXAMPLE01": "본문"})
        assert reader.of(MSG, self_channel="C099", self_thread="1788253544.408049") == (
            LinkedThread(name="테스트", body="본문", read_ok=True),
        )
        assert transcript.calls == [("C0EXAMPLE01", "1788253544.408049")]

    def test_a_same_channel_link_falls_back_to_its_attachment_when_the_read_fails(self):
        reader, _ = make_reader({})
        att = [{"is_msg_unfurl": True, "from_url": MSG, "text": "요점 정리해 줘"}]
        assert reader.of(
            MSG, self_channel="C0EXAMPLE01", attachments=att, self_thread="1788250000.000001"
        ) == (LinkedThread(name="테스트", body="요점 정리해 줘", read_ok=True),)

    def test_reads_only_up_to_upper_bound_count(self):
        bodies = {f"C{i:010d}": "본문" for i in range(5)}
        text = " ".join(
            f"https://example.slack.com/archives/C{i:010d}/p178825354440804{i}" for i in range(5)
        )
        reader, transcript = make_reader(bodies, max_links=2)
        assert len(reader.of(text, self_channel="C099")) == 2
        assert len(transcript.calls) == 2

    def test_upper_bound_applies_to_found_links_not_left_links(self):
        """Order is preserved: a link to the own channel placed first does not pull later
        links in under the cap."""
        bodies = {"C0EXAMPLEA1": "본문", "C0EXAMPLEA2": "본문"}
        text = (
            "https://example.slack.com/archives/C0EXAMPLE01/p1788253544408049 "
            "https://example.slack.com/archives/C0EXAMPLEA1/p1788253544408041 "
            "https://example.slack.com/archives/C0EXAMPLEA2/p1788253544408042"
        )
        reader, transcript = make_reader(bodies, max_links=2)
        assert reader.of(text, self_channel="C0EXAMPLE01") == (
            LinkedThread(name="C0EXAMPLEA1", body="본문", read_ok=True),
        )
        assert transcript.calls == [("C0EXAMPLEA1", "1788253544.408041")]

    def test_a_lookup_exception_does_not_block_the_request(self):
        class raising_stub:
            def read_thread(
                self, channel: str, thread_ts: str, before_ts: object = None
            ) -> TranscriptRead:
                raise RuntimeError("조회 실패")

        reader = LinkedThreadReader(
            transcript=raising_stub(), channel_name=lambda channel: "테스트", max_links=3
        )
        assert reader.of(MSG, self_channel="C099") == (
            LinkedThread(name="테스트", body="", read_ok=False),
        )

    def test_live_lookup_failure_revives_body_from_unfurl_attachment(self):
        """read_thread fails for channels the bot was not invited to; fall back to Slack's unfurl text."""
        reader, _ = make_reader({})
        att = [{
            "is_msg_unfurl": True,
            "from_url": MSG,
            "text": "미리보기로 복원한 본문",
        }]
        assert reader.of(MSG, self_channel="C099", attachments=att) == (
            LinkedThread(name="테스트", body="미리보기로 복원한 본문", read_ok=True),
        )

    def test_an_attachment_of_another_link_is_not_used_as_a_fallback(self):
        reader, _ = make_reader({})
        att = [{"is_msg_unfurl": True, "from_url": "https://x/archives/C9/p9", "text": "엉뚱"}]
        assert reader.of(MSG, self_channel="C099", attachments=att) == (
            LinkedThread(name="테스트", body="", read_ok=False),
        )

    def test_attachment_is_not_used_when_live_lookup_works(self):
        reader, _ = make_reader({"C0EXAMPLE01": "실시간 본문"})
        att = [{"is_msg_unfurl": True, "from_url": MSG, "text": "미리보기 본문"}]
        assert reader.of(MSG, self_channel="C099", attachments=att)[0].body == "실시간 본문"


def guidance(
    bodies: dict[str, str], *, max_links: int = 3, max_chars: int = 0
) -> LinkedThreadNote:
    reader, _ = make_reader(bodies, max_links=max_links)
    return LinkedThreadNote(reader, max_chars=max_chars)


class TestLinkedThreadGuidance:
    def test_without_a_link_it_is_an_empty_string(self):
        assert guidance({}).of("링크 없는 본문", self_channel="C099") == ""

    def test_loads_body_read_as_is(self):
        note = guidance({"C0EXAMPLE01": "[10:00 홍길동]\n안녕"}).of(MSG, self_channel="C099")
        assert "링크된 스레드 : 테스트" in note
        assert "[10:00 홍길동]\n안녕" in note
        assert "읽지 못했다" not in note

    def test_it_writes_that_an_unreadable_link_must_not_be_described(self):
        note = guidance({}).of(MSG, self_channel="C099")
        assert "읽지 못했다" in note
        assert "서술하지 않는다" in note

    def test_a_looked_up_empty_thread_is_not_reported_as_unreadable(self):
        """A successful lookup with nothing to copy must not be reported as unreadable."""
        note = guidance({"C0EXAMPLE01": ""}).of(MSG, self_channel="C099")
        assert "읽지 못했다" not in note
        assert "옮길 메시지가 없다" in note

    def test_if_the_note_total_exceeds_the_upper_bound_it_truncates_and_states_the_truncation(self):
        """Only each link body was capped, so many links made the note unbounded; the total needs a cap too."""
        bodies = {f"C{i:010d}": "가" * 5000 for i in range(3)}
        text = " ".join(
            f"https://example.slack.com/archives/C{i:010d}/p178825354440804{i}" for i in range(3)
        )
        note = guidance(bodies, max_chars=4000).of(text, self_channel="C099")
        assert len(note) < 4500
        assert "여기서 잘렸다" in note
        assert "아는 것처럼 쓰지 않는다" in note

    def test_does_not_cut_if_within_upper_bound(self):
        note = guidance({"C0EXAMPLE01": "짧은 본문"}, max_chars=4000).of(MSG, self_channel="C099")
        assert "여기서 잘렸다" not in note
        assert "짧은 본문" in note

    def test_disabled_if_upper_bound_is_0(self):
        note = guidance({"C0EXAMPLE01": "가" * 5000}, max_chars=0).of(MSG, self_channel="C099")
        assert "여기서 잘렸다" not in note
        assert len(note) > 5000

    def test_unfurl_attachment_body_goes_in_guidance_even_if_live_lookup_fails(self):
        """A link that could not be read still uses the poster's preview text as evidence."""
        att = [{"is_msg_unfurl": True, "from_url": MSG, "text": "미리보기 본문"}]
        note = guidance({}).of(MSG, self_channel="C099", attachments=att)
        assert "미리보기 본문" in note
        assert "읽지 못했다" not in note


class TestEngineAgnosticDelivery:
    """Is the linked thread body delivered to all three engines, for both new sessions and resume?

    As a system-prompt section it vanishes on codex resume, because codex attaches no
    developer_instructions on resume. Placing it in the request prompt keeps it the same.
    """

    @pytest.mark.parametrize("engine_type", ["claude", "codex", "gemini"])
    @pytest.mark.parametrize("resume", [False, True])
    def test_the_link_body_goes_into_the_execution_command(self, tmp_path, engine_type: str, resume: bool):
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.config.profile import Profile
        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.core.application import Application
        from slack_cli_agent.engine.base import EngineRequest

        mark = "----- 링크된 스레드 : 테스트 -----"
        profile = Profile.from_dict({
            "name": f"{engine_type}-test",
            "primary_engine": {"type": engine_type, "binary": engine_type, "model": "m"},
            "state_dir": str(tmp_path / "state"),
        })
        engine = Application._default_registry().create(engine_type, profile, RuntimeSettings())
        cmd = engine.build_command(
            EngineRequest(
                prompt=f"안녕\n\n{mark}\n\n본문",
                system_prompt="시스템 지침",
                session_id="11111111-1111-1111-1111-111111111111",
                resume=resume,
                model="m",
                effort="",
                workdir=tmp_path,
                trust_level=TrustLevel.GENERAL,
            )
        )
        assert any(mark in part for part in cmd)


class TestOwnerSessionReading:
    """Private links the bot was not invited to are re-read with the owner user session, on owner turns only.

    Calling it on non-owner turns would leak owner-only conversations into their answers.
    """

    def _reader(self, bot: dict[str, str], owner: dict[str, str]):
        bot_t, owner_t = recording_stub(bot), recording_stub(owner)
        reader = LinkedThreadReader(
            transcript=bot_t,
            channel_name=lambda channel: "",
            owner_transcript=owner_t,
            owner_channel_name=lambda channel: {"C0EXAMPLE01": "비공개-소통"}.get(channel, ""),
        )
        return reader, bot_t, owner_t

    def test_owner_turn_reads_links_bot_could_not_read_with_user_session(self):
        reader, _, owner_t = self._reader({}, {"C0EXAMPLE01": "[10:00 김]\n할증 요청"})
        assert reader.of(MSG, self_channel="C099", as_owner=True) == (
            LinkedThread(name="비공개-소통", body="[10:00 김]\n할증 요청", read_ok=True),
        )
        assert owner_t.calls == [("C0EXAMPLE01", "1788253544.408049")]

    def test_non_owner_turn_does_not_call_user_session(self):
        reader, _, owner_t = self._reader({}, {"C0EXAMPLE01": "할증 요청"})
        assert reader.of(MSG, self_channel="C099") == (
            LinkedThread(name="C0EXAMPLE01", body="", read_ok=False),
        )
        assert reader.of(MSG, self_channel="C099", as_owner=False)[0].read_ok is False
        assert owner_t.calls == []

    def test_non_owner_turn_uses_only_attachment_preview_fallback(self):
        reader, _, owner_t = self._reader({}, {"C0EXAMPLE01": "전체 대화"})
        att = [{"is_msg_unfurl": True, "from_url": MSG, "text": "미리보기 한 건"}]
        assert reader.of(MSG, self_channel="C099", attachments=att)[0].body == "미리보기 한 건"
        assert owner_t.calls == []

    def test_does_not_call_owner_session_even_on_owner_turn_if_bot_reads(self):
        reader, _, owner_t = self._reader({"C0EXAMPLE01": "봇 본문"}, {"C0EXAMPLE01": "x"})
        assert reader.of(MSG, self_channel="C099", as_owner=True)[0].body == "봇 본문"
        assert owner_t.calls == []

    def test_owner_turn_same_as_before_if_no_user_session(self):
        reader, _ = make_reader({})
        assert reader.of(MSG, self_channel="C099", as_owner=True) == (
            LinkedThread(name="테스트", body="", read_ok=False),
        )

    def test_falls_back_to_attachment_if_user_session_also_fails(self):
        reader, _, _ = self._reader({}, {})
        att = [{"is_msg_unfurl": True, "from_url": MSG, "text": "미리보기"}]
        assert reader.of(MSG, self_channel="C099", attachments=att, as_owner=True)[0].body == "미리보기"

    def test_guidance_also_passes_owner_flag(self):
        reader, _, owner_t = self._reader({}, {"C0EXAMPLE01": "비공개 본문"})
        note = LinkedThreadNote(reader)
        assert "비공개 본문" not in note.of(MSG, self_channel="C099")
        assert owner_t.calls == []
        assert "비공개 본문" in note.of(MSG, self_channel="C099", as_owner=True)


class _failure_transcript:
    def read_thread(self, channel, thread_ts, before_ts):
        return TranscriptRead(body="", read_ok=False)


def test_logs_that_fact_when_owner_turn_has_no_owner_session(caplog):
    import logging

    reader = LinkedThreadReader(_failure_transcript(), channel_name=lambda c: c)
    with caplog.at_level(logging.WARNING):
        out = reader.of("https://x.slack.com/archives/C0EXAMPLEPV/p1788253544408049", as_owner=True)
    assert out[0].read_ok is False
    assert any("소유자 세션" in r.getMessage() for r in caplog.records)


def test_non_owner_turn_does_not_log_owner_session_absence(caplog):
    import logging

    reader = LinkedThreadReader(_failure_transcript(), channel_name=lambda c: c)
    with caplog.at_level(logging.WARNING):
        reader.of("https://x.slack.com/archives/C0EXAMPLEPV/p1788253544408049")
    assert not any("소유자 세션" in r.getMessage() for r in caplog.records)


class _recording_transcript:
    def __init__(self):
        self.calls = []

    def read_thread(self, channel, thread_ts, before_ts):
        self.calls.append(channel)
        return TranscriptRead(body="[10:00 오너]\n개인 대화", read_ok=True)


def test_even_in_owner_turn_personal_conversation_link_is_not_read_with_owner_session():
    owner = _recording_transcript()
    reader = LinkedThreadReader(_failure_transcript(), channel_name=lambda c: c, owner_transcript=owner)
    out = reader.of("https://x.slack.com/archives/D0DM000001/p1788253544408049", as_owner=True)
    assert owner.calls == []
    assert out[0].read_ok is False


def test_owner_turn_private_channel_link_is_read_with_owner_session():
    owner = _recording_transcript()
    reader = LinkedThreadReader(_failure_transcript(), channel_name=lambda c: c, owner_transcript=owner)
    out = reader.of("https://x.slack.com/archives/C0EXAMPLEPV/p1788253544408049", as_owner=True)
    assert owner.calls == ["C0EXAMPLEPV"]
    assert out[0].read_ok is True
