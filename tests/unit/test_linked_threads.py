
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


class Test링크파싱:
    def test_permalink_을_채널과_시각으로_나눈다(self):
        assert parse_slack_links(f"이것 봐 {MSG} 어때") == (
            SlackLink(channel="C0EXAMPLE01", ts="1788253544.408049", thread_ts="1788253544.408049"),
        )

    def test_답글_링크는_thread_ts_쿼리를_부모로_쓴다(self):
        link = parse_slack_links(REPLY)[0]
        assert link.ts == "1788253599.111222"
        assert link.thread_ts == "1788253544.408049"

    def test_같은_스레드를_가리키는_링크는_한_번만_낸다(self):
        assert len(parse_slack_links(f"{MSG}\n{REPLY}")) == 1

    def test_링크가_없으면_빈_결과다(self):
        assert parse_slack_links("링크 없는 본문") == ()
        assert parse_slack_links(None) == ()

    def test_DM_과_비공개_채널_링크도_읽는다(self):
        text = "https://example.slack.com/archives/D07ABC123/p1788253544408049"
        assert parse_slack_links(text)[0].channel == "D07ABC123"


class 기록대역:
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


def 리더(bodies: dict[str, str], *, max_links: int = 3) -> tuple[LinkedThreadReader, 기록대역]:
    transcript = 기록대역(bodies)
    reader = LinkedThreadReader(
        transcript=transcript,
        channel_name=lambda channel: {"C0EXAMPLE01": "테스트"}.get(channel, ""),
        max_links=max_links,
    )
    return reader, transcript


class Test링크된스레드읽기:
    def test_읽은_스레드를_채널명과_함께_낸다(self):
        reader, _ = 리더({"C0EXAMPLE01": "[10:00 홍길동]\n안녕"})
        assert reader.of(MSG, self_channel="C099") == (
            LinkedThread(name="테스트", body="[10:00 홍길동]\n안녕", read_ok=True),
        )

    def test_못_읽으면_읽기_실패로_남는다(self):
        reader, _ = 리더({})
        assert reader.of(MSG, self_channel="C099") == (
            LinkedThread(name="테스트", body="", read_ok=False),
        )

    def test_조회는_됐고_옮길_메시지가_없으면_실패가_아니다(self):
        reader, _ = 리더({"C0EXAMPLE01": ""})
        assert reader.of(MSG, self_channel="C099") == (
            LinkedThread(name="테스트", body="", read_ok=True),
        )

    def test_이름을_모르면_채널_ID_를_쓴다(self):
        reader, _ = 리더({"D07ABC123": "본문"})
        text = "https://example.slack.com/archives/D07ABC123/p1788253544408049"
        assert reader.of(text, self_channel="C099")[0].name == "D07ABC123"

    def test_지금_대화_자신을_가리키는_링크는_건너뛴다(self):
        reader, transcript = 리더({"C0EXAMPLE01": "본문"})
        assert reader.of(MSG, self_channel="C0EXAMPLE01") == ()
        assert transcript.calls == []

    def test_상한_개수까지만_읽는다(self):
        bodies = {f"C{i:010d}": "본문" for i in range(5)}
        text = " ".join(
            f"https://example.slack.com/archives/C{i:010d}/p178825354440804{i}" for i in range(5)
        )
        reader, transcript = 리더(bodies, max_links=2)
        assert len(reader.of(text, self_channel="C099")) == 2
        assert len(transcript.calls) == 2

    def test_상한은_찾은_링크에_걸리고_남긴_링크에_걸리지_않는다(self):
        """Order is preserved: a link to the own channel placed first does not pull later
        links in under the cap."""
        bodies = {"C0000000001": "본문", "C0000000002": "본문"}
        text = (
            "https://example.slack.com/archives/C0EXAMPLE01/p1788253544408049 "
            "https://example.slack.com/archives/C0000000001/p1788253544408041 "
            "https://example.slack.com/archives/C0000000002/p1788253544408042"
        )
        reader, transcript = 리더(bodies, max_links=2)
        assert reader.of(text, self_channel="C0EXAMPLE01") == (
            LinkedThread(name="C0000000001", body="본문", read_ok=True),
        )
        assert transcript.calls == [("C0000000001", "1788253544.408041")]

    def test_조회가_예외를_내도_요청을_막지_않는다(self):
        class 터지는대역:
            def read_thread(
                self, channel: str, thread_ts: str, before_ts: object = None
            ) -> TranscriptRead:
                raise RuntimeError("조회 실패")

        reader = LinkedThreadReader(
            transcript=터지는대역(), channel_name=lambda channel: "테스트", max_links=3
        )
        assert reader.of(MSG, self_channel="C099") == (
            LinkedThread(name="테스트", body="", read_ok=False),
        )

    def test_실시간_조회_실패는_언퍼얼_첨부로_본문을_되살린다(self):
        """read_thread fails for channels the bot was not invited to; fall back to Slack's unfurl text."""
        reader, _ = 리더({})
        att = [{
            "is_msg_unfurl": True,
            "from_url": MSG,
            "text": "미리보기로 복원한 본문",
        }]
        assert reader.of(MSG, self_channel="C099", attachments=att) == (
            LinkedThread(name="테스트", body="미리보기로 복원한 본문", read_ok=True),
        )

    def test_다른_링크의_첨부는_폴백으로_쓰지_않는다(self):
        reader, _ = 리더({})
        att = [{"is_msg_unfurl": True, "from_url": "https://x/archives/C9/p9", "text": "엉뚱"}]
        assert reader.of(MSG, self_channel="C099", attachments=att) == (
            LinkedThread(name="테스트", body="", read_ok=False),
        )

    def test_실시간_조회가_되면_첨부를_쓰지_않는다(self):
        reader, _ = 리더({"C0EXAMPLE01": "실시간 본문"})
        att = [{"is_msg_unfurl": True, "from_url": MSG, "text": "미리보기 본문"}]
        assert reader.of(MSG, self_channel="C099", attachments=att)[0].body == "실시간 본문"


def 안내(
    bodies: dict[str, str], *, max_links: int = 3, max_chars: int = 0
) -> LinkedThreadNote:
    reader, _ = 리더(bodies, max_links=max_links)
    return LinkedThreadNote(reader, max_chars=max_chars)


class Test링크된스레드안내:
    def test_링크가_없으면_빈_문자열이다(self):
        assert 안내({}).of("링크 없는 본문", self_channel="C099") == ""

    def test_읽은_본문을_그대로_싣는다(self):
        note = 안내({"C0EXAMPLE01": "[10:00 홍길동]\n안녕"}).of(MSG, self_channel="C099")
        assert "링크된 스레드 : 테스트" in note
        assert "[10:00 홍길동]\n안녕" in note
        assert "읽지 못했다" not in note

    def test_못_읽은_링크는_서술하지_말라고_적는다(self):
        note = 안내({}).of(MSG, self_channel="C099")
        assert "읽지 못했다" in note
        assert "서술하지 않는다" in note

    def test_조회된_빈_스레드를_읽지_못했다고_적지_않는다(self):
        """A successful lookup with nothing to copy must not be reported as unreadable."""
        note = 안내({"C0EXAMPLE01": ""}).of(MSG, self_channel="C099")
        assert "읽지 못했다" not in note
        assert "옮길 메시지가 없다" in note

    def test_노트_합계가_상한을_넘으면_자르고_잘린_사실을_적는다(self):
        """Only each link body was capped, so many links made the note unbounded; the total needs a cap too."""
        bodies = {f"C{i:010d}": "가" * 5000 for i in range(3)}
        text = " ".join(
            f"https://example.slack.com/archives/C{i:010d}/p178825354440804{i}" for i in range(3)
        )
        note = 안내(bodies, max_chars=4000).of(text, self_channel="C099")
        assert len(note) < 4500
        assert "여기서 잘렸다" in note
        assert "아는 것처럼 쓰지 않는다" in note

    def test_상한_안이면_자르지_않는다(self):
        note = 안내({"C0EXAMPLE01": "짧은 본문"}, max_chars=4000).of(MSG, self_channel="C099")
        assert "여기서 잘렸다" not in note
        assert "짧은 본문" in note

    def test_상한이_0_이면_끈다(self):
        note = 안내({"C0EXAMPLE01": "가" * 5000}, max_chars=0).of(MSG, self_channel="C099")
        assert "여기서 잘렸다" not in note
        assert len(note) > 5000

    def test_실시간_실패해도_언퍼얼_첨부_본문을_안내에_싣는다(self):
        """A link that could not be read still uses the poster's preview text as evidence."""
        att = [{"is_msg_unfurl": True, "from_url": MSG, "text": "미리보기 본문"}]
        note = 안내({}).of(MSG, self_channel="C099", attachments=att)
        assert "미리보기 본문" in note
        assert "읽지 못했다" not in note


class Test엔진무관_전달:
    """Is the linked thread body delivered to all three engines, for both new sessions and resume?

    As a system-prompt section it vanishes on codex resume, because codex attaches no
    developer_instructions on resume. Placing it in the request prompt keeps it the same.
    """

    @pytest.mark.parametrize("engine_type", ["claude", "codex", "gemini"])
    @pytest.mark.parametrize("resume", [False, True])
    def test_링크_본문이_실행_명령에_들어간다(self, tmp_path, engine_type: str, resume: bool):
        from slack_cli_agent.auth.principal import TrustLevel
        from slack_cli_agent.config.profile import Profile
        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.core.application import Application
        from slack_cli_agent.engine.base import EngineRequest

        마크 = "----- 링크된 스레드 : 테스트 -----"
        profile = Profile.from_dict({
            "name": f"{engine_type}-test",
            "primary_engine": {"type": engine_type, "binary": engine_type, "model": "m"},
            "state_dir": str(tmp_path / "state"),
        })
        engine = Application._default_registry().create(engine_type, profile, RuntimeSettings())
        cmd = engine.build_command(
            EngineRequest(
                prompt=f"안녕\n\n{마크}\n\n본문",
                system_prompt="시스템 지침",
                session_id="11111111-1111-1111-1111-111111111111",
                resume=resume,
                model="m",
                effort="",
                workdir=tmp_path,
                trust_level=TrustLevel.GENERAL,
            )
        )
        assert any(마크 in part for part in cmd)


class Test소유자세션읽기:
    """Private links the bot was not invited to are re-read with the owner user session, on owner turns only.

    Calling it on non-owner turns would leak owner-only conversations into their answers.
    """

    def _reader(self, bot: dict[str, str], owner: dict[str, str]):
        bot_t, owner_t = 기록대역(bot), 기록대역(owner)
        reader = LinkedThreadReader(
            transcript=bot_t,
            channel_name=lambda channel: "",
            owner_transcript=owner_t,
            owner_channel_name=lambda channel: {"C0EXAMPLE01": "비공개-소통"}.get(channel, ""),
        )
        return reader, bot_t, owner_t

    def test_소유자_턴은_봇이_못_읽은_링크를_사용자_세션으로_읽는다(self):
        reader, _, owner_t = self._reader({}, {"C0EXAMPLE01": "[10:00 김]\n할증 요청"})
        assert reader.of(MSG, self_channel="C099", as_owner=True) == (
            LinkedThread(name="비공개-소통", body="[10:00 김]\n할증 요청", read_ok=True),
        )
        assert owner_t.calls == [("C0EXAMPLE01", "1788253544.408049")]

    def test_비소유자_턴은_사용자_세션을_부르지_않는다(self):
        reader, _, owner_t = self._reader({}, {"C0EXAMPLE01": "할증 요청"})
        assert reader.of(MSG, self_channel="C099") == (
            LinkedThread(name="C0EXAMPLE01", body="", read_ok=False),
        )
        assert reader.of(MSG, self_channel="C099", as_owner=False)[0].read_ok is False
        assert owner_t.calls == []

    def test_비소유자_턴은_첨부_미리보기_폴백만_쓴다(self):
        reader, _, owner_t = self._reader({}, {"C0EXAMPLE01": "전체 대화"})
        att = [{"is_msg_unfurl": True, "from_url": MSG, "text": "미리보기 한 건"}]
        assert reader.of(MSG, self_channel="C099", attachments=att)[0].body == "미리보기 한 건"
        assert owner_t.calls == []

    def test_봇이_읽으면_소유자_턴이어도_사용자_세션을_부르지_않는다(self):
        reader, _, owner_t = self._reader({"C0EXAMPLE01": "봇 본문"}, {"C0EXAMPLE01": "x"})
        assert reader.of(MSG, self_channel="C099", as_owner=True)[0].body == "봇 본문"
        assert owner_t.calls == []

    def test_사용자_세션이_없으면_소유자_턴도_종전과_같다(self):
        reader, _ = 리더({})
        assert reader.of(MSG, self_channel="C099", as_owner=True) == (
            LinkedThread(name="테스트", body="", read_ok=False),
        )

    def test_사용자_세션도_실패하면_첨부_폴백으로_간다(self):
        reader, _, _ = self._reader({}, {})
        att = [{"is_msg_unfurl": True, "from_url": MSG, "text": "미리보기"}]
        assert reader.of(MSG, self_channel="C099", attachments=att, as_owner=True)[0].body == "미리보기"

    def test_안내도_소유자_여부를_넘긴다(self):
        reader, _, owner_t = self._reader({}, {"C0EXAMPLE01": "비공개 본문"})
        note = LinkedThreadNote(reader)
        assert "비공개 본문" not in note.of(MSG, self_channel="C099")
        assert owner_t.calls == []
        assert "비공개 본문" in note.of(MSG, self_channel="C099", as_owner=True)


class _실패대화록:
    def read_thread(self, channel, thread_ts, before_ts):
        return TranscriptRead(body="", read_ok=False)


def test_소유자_턴인데_소유자_세션이_없으면_그_사실을_로그에_남긴다(caplog):
    import logging

    reader = LinkedThreadReader(_실패대화록(), channel_name=lambda c: c)
    with caplog.at_level(logging.WARNING):
        out = reader.of("https://x.slack.com/archives/C0PRIV0001/p1788253544408049", as_owner=True)
    assert out[0].read_ok is False
    assert any("소유자 세션" in r.getMessage() for r in caplog.records)


def test_비소유자_턴은_소유자_세션_부재를_로그에_남기지_않는다(caplog):
    import logging

    reader = LinkedThreadReader(_실패대화록(), channel_name=lambda c: c)
    with caplog.at_level(logging.WARNING):
        reader.of("https://x.slack.com/archives/C0PRIV0001/p1788253544408049")
    assert not any("소유자 세션" in r.getMessage() for r in caplog.records)


class _기록대화록:
    def __init__(self):
        self.calls = []

    def read_thread(self, channel, thread_ts, before_ts):
        self.calls.append(channel)
        return TranscriptRead(body="[10:00 오너]\n개인 대화", read_ok=True)


def test_소유자_턴이라도_개인_대화_링크는_소유자_세션으로_읽지_않는다():
    owner = _기록대화록()
    reader = LinkedThreadReader(_실패대화록(), channel_name=lambda c: c, owner_transcript=owner)
    out = reader.of("https://x.slack.com/archives/D0DM000001/p1788253544408049", as_owner=True)
    assert owner.calls == []
    assert out[0].read_ok is False


def test_소유자_턴의_비공개_채널_링크는_소유자_세션으로_읽는다():
    owner = _기록대화록()
    reader = LinkedThreadReader(_실패대화록(), channel_name=lambda c: c, owner_transcript=owner)
    out = reader.of("https://x.slack.com/archives/C0PRIV0001/p1788253544408049", as_owner=True)
    assert owner.calls == ["C0PRIV0001"]
    assert out[0].read_ok is True
