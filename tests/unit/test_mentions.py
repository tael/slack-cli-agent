"""Rendering mentions for the transcript: a bare <@U...> leaves the model unable to tell who
is who, and it once swapped speaker and addressee because of it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from identity_support import fake_identity

from slack_cli_agent.slack.mentions import SelfMentionStripper
from slack_cli_agent.slack.names import UserGroupNameResolver


def 이름표(표: dict[str, str]):
    return lambda user_id: 표.get(user_id, "")


class Test그룹_이름_해석기:
    class 대역:
        def __init__(self, 그룹들: list[dict[str, Any]]) -> None:
            self.그룹들 = 그룹들
            self.호출 = 0

        def usergroups_list(self) -> dict[str, Any]:
            self.호출 += 1
            return {"usergroups": self.그룹들}

    def test_핸들을_우선_쓴다(self) -> None:
        client = self.대역([{"id": "S1", "handle": "data", "name": "데이터팀"}])
        assert UserGroupNameResolver(client).resolve("S1") == "data"

    def test_핸들이_없으면_이름을_쓴다(self) -> None:
        client = self.대역([{"id": "S1", "name": "데이터팀"}])
        assert UserGroupNameResolver(client).resolve("S1") == "데이터팀"

    def test_한_번만_조회한다(self) -> None:
        """Group membership rarely changes."""
        client = self.대역([{"id": "S1", "handle": "data"}])
        resolver = UserGroupNameResolver(client)
        resolver.resolve("S1")
        resolver.resolve("S1")
        resolver.resolve("S2")
        assert client.호출 == 1

    def test_조회가_실패하면_빈_값이다(self) -> None:
        class 터지는대역:
            def usergroups_list(self) -> dict[str, Any]:
                raise RuntimeError("scope 없음")

        assert UserGroupNameResolver(터지는대역()).resolve("S1") == ""


class Test대화록은_본문을_그대로_두고_머리에_방향을_적는다:
    """Rewriting the body to plain names made the model copy them into its answer, where Slack
    does not link them, so the person called never got notified. Direction goes in the line head.
    """

    class 대역클라이언트:
        def __init__(self, messages: list[dict[str, Any]]) -> None:
            self._messages = messages

        def conversations_replies(self, **_: Any) -> dict[str, Any]:
            return {"messages": self._messages}

    def 대화록(self, text: str, **kwargs: Any) -> str:
        from identity_support import fake_identity

        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.observability.notices import NoticeCatalog
        from slack_cli_agent.slack.transcript import TranscriptBuilder

        client = self.대역클라이언트([{"ts": "1700000000.000001", "user": "U1", "text": text}])
        builder = TranscriptBuilder(
            client, RuntimeSettings(), NoticeCatalog(),
            name_resolver=이름표({"U1": "김철수", "U2": "임꺽정"}),
            identity=fake_identity(), bot_display_name="테스트봇",
            **kwargs,
        )
        return builder.thread_transcript("C1", "1700000000.000001", before_ts=None)

    def test_본문은_슬랙_원문_그대로다(self) -> None:
        body = self.대화록("<@U2> 어제 그거 봤어?")
        assert "<@U2> 어제 그거 봤어?" in body

    def test_부른_사람을_줄_머리에_적는다(self) -> None:
        body = self.대화록("<@U2> 어제 그거 봤어?")
        assert "김철수 <@U1> -> 임꺽정]" in body

    def test_아무도_안_불렀으면_화자만_적는다(self) -> None:
        body = self.대화록("혼잣말")
        assert "->" not in body
        assert "김철수 <@U1>]" in body

    def test_그룹을_부른_것도_머리에_적는다(self) -> None:
        body = self.대화록("<!subteam^S1> 확인 부탁", group_resolver=lambda gid: "데이터팀")
        assert "김철수 <@U1> -> @데이터팀 그룹]" in body
        assert "<!subteam^S1> 확인 부탁" in body

    def test_방송_멘션도_머리에_적는다(self) -> None:
        body = self.대화록("<!here> 잠깐만")
        assert "김철수 <@U1> -> 이 자리 모두]" in body


class Test그룹_조회_실패_처리:
    """A failed group lookup must neither be cached forever nor retried on every message."""

    class 대역:
        def __init__(self, *응답들: Any) -> None:
            self.응답들 = list(응답들)
            self.호출 = 0

        def usergroups_list(self) -> Any:
            self.호출 += 1
            답 = self.응답들[min(self.호출 - 1, len(self.응답들) - 1)]
            if isinstance(답, Exception):
                raise 답
            return 답

    def test_ok_거짓_응답은_성공으로_굳히지_않는다(self) -> None:
        client = self.대역(
            {"ok": False, "error": "missing_scope"},
            {"ok": True, "usergroups": [{"id": "S1", "handle": "data"}]},
        )
        시계 = [0.0]
        resolver = UserGroupNameResolver(client, retry_interval_sec=10.0, clock=lambda: 시계[0])
        assert resolver.resolve("S1") == ""
        시계[0] = 20.0
        assert resolver.resolve("S1") == "data"

    def test_실패_뒤_간격_안에는_다시_부르지_않는다(self) -> None:
        client = self.대역(RuntimeError("missing_scope"))
        시계 = [0.0]
        resolver = UserGroupNameResolver(client, retry_interval_sec=10.0, clock=lambda: 시계[0])
        resolver.resolve("S1")
        시계[0] = 5.0
        resolver.resolve("S1")
        resolver.resolve("S2")
        assert client.호출 == 1

    def test_간격이_지나면_다시_부른다(self) -> None:
        """A scope granted later takes effect without a restart."""
        client = self.대역(RuntimeError("missing_scope"))
        시계 = [0.0]
        resolver = UserGroupNameResolver(client, retry_interval_sec=10.0, clock=lambda: 시계[0])
        resolver.resolve("S1")
        시계[0] = 11.0
        resolver.resolve("S1")
        assert client.호출 == 2


class Test공지는_원본으로_판정한다:
    def test_멘션이_든_공지_문구도_걸러낸다(self) -> None:
        """Substituting first stops the notice text from matching, so it leaks into the transcript."""
        from identity_support import fake_identity

        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.observability.notices import NoticeCatalog
        from slack_cli_agent.slack.transcript import TranscriptBuilder

        공지 = "<@U1> 님 답이 늦었어요."
        client = Test대화록은_본문을_그대로_두고_머리에_방향을_적는다.대역클라이언트(
            [{"ts": "1700000000.000001", "user": "U1", "text": 공지}]
        )
        builder = TranscriptBuilder(
            client, RuntimeSettings(), NoticeCatalog({"늦음": 공지}),
            name_resolver=이름표({"U1": "김철수"}),
            identity=fake_identity(), bot_display_name="테스트봇",
        )
        assert builder.thread_transcript("C1", "1700000000.000001", before_ts=None) == ""


class Test추가_메시지도_대화록과_같은_형식이다:
    """Different notation in the transcript and the addendum makes the model see two people."""

    def test_본문은_원문이고_방향은_머리에_있다(self) -> None:
        from identity_support import fake_identity

        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.observability.notices import NoticeCatalog
        from slack_cli_agent.slack.late_addendum import LateAddendumChecker

        class 대역기록:
            def read_thread(
                self, channel: str, thread_ts: str, limit: int
            ) -> list[Mapping[str, Any]]:
                return [{"ts": "1700000002.000001", "user": "U2", "text": "<@U1> 이것도 봐줘"}]

            def read_history(
                self, channel: str, oldest: float, limit: int
            ) -> list[Mapping[str, Any]] | None:
                return []

        checker = LateAddendumChecker(
            대역기록(), NoticeCatalog(), 이름표({"U1": "김철수", "U2": "임꺽정"}),
            RuntimeSettings(), identity=fake_identity(), bot_display_name="테스트봇",
        )
        body, _ = checker.check("C1", "1700000000.000001", "1700000001.000001")
        assert "임꺽정 <@U2> -> 김철수]" in body
        assert "<@U1> 이것도 봐줘" in body


class Test2차_리뷰_지적:
    def test_해석한_이름에_골뱅이가_붙어_있어도_한_번만_붙인다(self) -> None:
        from slack_cli_agent.slack.mentions import CalledNames

        보기 = CalledNames(이름표({}), group_resolver=lambda gid: "@data")
        assert 보기.called_in("<!subteam^S1> 확인") == ("@data 그룹",)

    def test_기동_뒤_생긴_그룹은_간격이_지나면_다시_조회한다(self) -> None:
        """One success used to stop all later lookups, leaving a new group raw forever."""
        client = Test그룹_조회_실패_처리.대역(
            {"usergroups": [{"id": "S1", "handle": "data"}]},
            {"usergroups": [{"id": "S1", "handle": "data"}, {"id": "S2", "handle": "ops"}]},
        )
        시계 = [0.0]
        resolver = UserGroupNameResolver(client, retry_interval_sec=10.0, clock=lambda: 시계[0])
        assert resolver.resolve("S1") == "data"
        assert resolver.resolve("S2") == ""
        시계[0] = 20.0
        assert resolver.resolve("S2") == "ops"

    def test_아는_그룹을_물으면_다시_조회하지_않는다(self) -> None:
        client = Test그룹_조회_실패_처리.대역({"usergroups": [{"id": "S1", "handle": "data"}]})
        시계 = [0.0]
        resolver = UserGroupNameResolver(client, retry_interval_sec=10.0, clock=lambda: 시계[0])
        resolver.resolve("S1")
        시계[0] = 20.0
        resolver.resolve("S1")
        assert client.호출 == 1

    def test_응답이_없으면_실패로_본다(self) -> None:
        client = Test그룹_조회_실패_처리.대역(None, {"usergroups": [{"id": "S1", "handle": "data"}]})
        시계 = [0.0]
        resolver = UserGroupNameResolver(client, retry_interval_sec=10.0, clock=lambda: 시계[0])
        assert resolver.resolve("S1") == ""
        시계[0] = 20.0
        assert resolver.resolve("S1") == "data"

    def test_추가_메시지도_그룹_해석기를_쓴다(self) -> None:
        from identity_support import fake_identity

        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.observability.notices import NoticeCatalog
        from slack_cli_agent.slack.late_addendum import LateAddendumChecker

        class 대역기록:
            def read_thread(
                self, channel: str, thread_ts: str, limit: int
            ) -> list[Mapping[str, Any]]:
                return [{"ts": "1700000002.000001", "user": "U2", "text": "<!subteam^S1> 봐줘"}]

            def read_history(
                self, channel: str, oldest: float, limit: int
            ) -> list[Mapping[str, Any]] | None:
                return []

        checker = LateAddendumChecker(
            대역기록(), NoticeCatalog(), 이름표({"U2": "임꺽정"}),
            RuntimeSettings(), identity=fake_identity(), bot_display_name="테스트봇",
            group_resolver=lambda gid: "데이터팀",
        )
        body, _ = checker.check("C1", "1700000000.000001", "1700000001.000001")
        assert "임꺽정 <@U2> -> @데이터팀 그룹]" in body
        assert "<!subteam^S1> 봐줘" in body


class Test자기_멘션만_지운다:
    """Stripping every mention from the incoming body loses who was called."""

    def _지우개(self, user_id: str = "U_BOT") -> SelfMentionStripper:
        return SelfMentionStripper(fake_identity(user_id=user_id))

    def test_봇_자신의_멘션을_지운다(self) -> None:
        assert self._지우개().remove_self("<@U_BOT> 배포 상태 알려줘") == "배포 상태 알려줘"

    def test_파이프가_붙은_형태도_지운다(self) -> None:
        assert self._지우개().remove_self("<@U_BOT|신지> 확인") == "확인"

    def test_남의_멘션은_남긴다(self) -> None:
        assert self._지우개().remove_self("<@U_BOT> <@U9> 에게 물어봐") == "<@U9> 에게 물어봐"

    def test_문장_안의_자기_멘션도_지운다(self) -> None:
        """Two spaces are left behind: collapsing them would change indentation inside code blocks."""
        assert self._지우개().remove_self("아까 <@U_BOT> 가 말한 것") == "아까  가 말한 것"

    def test_신원을_모르면_선두_멘션만_지운다(self) -> None:
        """Admin commands match on this body, so a leading mention breaks every command, while
        stripping the later ones would again lose who was called.
        """
        지우개 = SelfMentionStripper(fake_identity(user_id=""))
        assert 지우개.remove_self("<@U_BOT> <@U9> !ping") == "<@U9> !ping"

    def test_신원을_모르면_그룹_멘션은_안_건드린다(self) -> None:
        지우개 = SelfMentionStripper(fake_identity(user_id=""))
        assert 지우개.remove_self("<!subteam^S1> 봐줘") == "<!subteam^S1> 봐줘"

    def test_신원_조회가_터져도_요청이_안_깨진다(self) -> None:
        class 터지는신원:
            @property
            def user_id(self) -> str:
                raise RuntimeError("조회 실패")

        assert SelfMentionStripper(터지는신원()).remove_self("<@U_BOT> !ping") == "!ping"


class Test불린_사람_수집:
    """Built instead of rewriting the body: a rewritten name gets copied into the answer, where
    Slack will not link it and the person called never hears about it.
    """

    def 수집기(self, **kwargs: Any):
        from slack_cli_agent.slack.mentions import CalledNames

        return CalledNames(이름표({"U1": "김철수", "U2": "임꺽정"}), **kwargs)

    def test_사용자_멘션에서_이름을_모은다(self) -> None:
        assert self.수집기().called_in("<@U2> 어제 그거 봤어?") == ("임꺽정",)

    def test_같은_사람을_두_번_안_센다(self) -> None:
        assert self.수집기().called_in("<@U2> <@U2> 봐줘") == ("임꺽정",)

    def test_나온_차례대로_모은다(self) -> None:
        assert self.수집기().called_in("<@U2> 와 <@U1>") == ("임꺽정", "김철수")

    def test_못_푼_사용자는_안_넣는다(self) -> None:
        """Without a name there is no direction to state."""
        assert self.수집기().called_in("<@U9> 봐줘") == ()

    def test_그룹은_그룹_표시를_붙인다(self) -> None:
        수집 = self.수집기(group_resolver=lambda gid: "데이터팀")
        assert 수집.called_in("<!subteam^S1> 확인 부탁") == ("@데이터팀 그룹",)

    def test_그룹_해석기가_없으면_안_넣는다(self) -> None:
        assert self.수집기().called_in("<!subteam^S1> 확인") == ()

    def test_여기_모두를_부른_것도_센다(self) -> None:
        assert self.수집기().called_in("<!here> 잠깐만") == ("이 자리 모두",)

    def test_채널_모두를_부른_것도_센다(self) -> None:
        assert self.수집기().called_in("<!channel> 공지") == ("채널 모두",)

    def test_사용자를_그룹보다_앞에_둔다(self) -> None:
        수집 = self.수집기(group_resolver=lambda gid: "데이터팀")
        assert 수집.called_in("<!subteam^S1> 와 <@U1>") == ("김철수", "@데이터팀 그룹")

    def test_부른_사람이_없으면_빈_값이다(self) -> None:
        assert self.수집기().called_in("그냥 혼잣말") == ()

    def test_조회가_터져도_요청을_안_깬다(self) -> None:
        def 터짐(user_id: str) -> str:
            raise RuntimeError("슬랙 오류")

        from slack_cli_agent.slack.mentions import CalledNames

        assert CalledNames(터짐).called_in("<@U1> 봐줘") == ()


class Test안내문과_대화록_형식이_맞는다:
    """The prompt text already described this format; only the builder lagged, so the model was
    told to look for an arrow that was not there.
    """

    def 안내문(self) -> str:
        from pathlib import Path

        import slack_cli_agent

        path = Path(slack_cli_agent.__file__).parent / "assets" / "prompts" / "direction_note.md"
        return path.read_text(encoding="utf-8")

    def test_안내문이_말하는_화살표를_대화록이_실제로_낸다(self) -> None:
        assert "[시각 화자 -> 수신자]" in self.안내문()
        본문 = Test대화록은_본문을_그대로_두고_머리에_방향을_적는다().대화록("<@U2> 봐줘")
        assert " -> " in 본문.splitlines()[0]

    def test_안내문이_쓰라는_표기가_본문에_남아_있다(self) -> None:
        """The prompt tells the model to reuse the <@...> notation, so the body must still have it."""
        assert "대화록 본문의 <@...> 표기를 그대로 쓴다" in self.안내문()
        본문 = Test대화록은_본문을_그대로_두고_머리에_방향을_적는다().대화록("<@U2> 봐줘")
        assert "<@U2>" in 본문


class Test중복_제거는_이름이_아니라_대상으로_한다:
    """Users are counted by ID and broadcasts by keyword: counting by name would merge two
    different people who share a display name.
    """

    def 수집기(self, 표: dict[str, str], **kwargs: Any):
        from slack_cli_agent.slack.mentions import CalledNames

        return CalledNames(이름표(표), **kwargs)

    def test_이름이_같은_다른_사람을_둘_다_센다(self) -> None:
        수집 = self.수집기({"U1": "김민수", "U2": "김민수"})
        assert 수집.called_in("<@U1> <@U2> 봐줘") == ("김민수", "김민수")

    def test_채널과_전체는_따로_센다(self) -> None:
        수집 = self.수집기({})
        assert 수집.called_in("<!channel> <!everyone>") == ("채널 모두", "채널 모두")

    def test_같은_방송을_두_번_쓰면_한_번만_센다(self) -> None:
        수집 = self.수집기({})
        assert 수집.called_in("<!here> <!here>") == ("이 자리 모두",)

    def test_같은_그룹을_두_번_쓰면_한_번만_센다(self) -> None:
        수집 = self.수집기({}, group_resolver=lambda gid: "데이터팀")
        assert 수집.called_in("<!subteam^S1> <!subteam^S1>") == ("@데이터팀 그룹",)


class Test그룹_조회가_안_되면_붙어_있는_표기를_쓴다:
    """On lookup failure fall back to the handle carried in the mention; a missing name must not
    throw away the direction entirely.
    """

    def 수집기(self, **kwargs: Any):
        from slack_cli_agent.slack.mentions import CalledNames

        return CalledNames(이름표({}), **kwargs)

    def test_해석기가_없으면_붙어_있는_핸들을_쓴다(self) -> None:
        assert self.수집기().called_in("<!subteam^S1|@ops> 봐줘") == ("@ops 그룹",)

    def test_해석에_실패해도_붙어_있는_핸들을_쓴다(self) -> None:
        수집 = self.수집기(group_resolver=lambda gid: "")
        assert 수집.called_in("<!subteam^S1|@ops> 봐줘") == ("@ops 그룹",)

    def test_붙어_있는_표기도_없으면_안_넣는다(self) -> None:
        assert self.수집기().called_in("<!subteam^S1> 봐줘") == ()
