"""BotIdentity: deciding this bot's own Slack identity.

The grounds for telling its own words from another bot's are gathered in one place.
If several classes each hold the same decision, component tests all pass even when
the assembly injects a value into only some of them. That actually happened:
`Application`, `TranscriptBuilder` and `EventListener` each implemented the same
`_is_self`, and the assembly passed `bot_id` to only one of them.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from slack_cli_agent.slack.identity import SlackBotIdentity


class FakeAuthClient:

    def __init__(self, result: dict[str, Any] | None = None, exc: Exception | None = None) -> None:
        self.result = result if result is not None else {"ok": True, "user_id": "U_ME", "bot_id": "B_ME"}
        self.exc = exc
        self.calls = 0

    def auth_test(self, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.result


class Test신원조회:
    def test_한번만_조회한다(self) -> None:
        client = FakeAuthClient()
        identity = SlackBotIdentity(client)
        identity.is_self({"bot_id": "B_ME"})
        identity.is_self({"user": "U_ME"})
        assert identity.user_id == "U_ME"
        assert identity.bot_id == "B_ME"
        assert client.calls == 1

    def test_조회_전에는_신원을_모른다(self) -> None:
        client = FakeAuthClient()
        identity = SlackBotIdentity(client)
        assert client.calls == 0
        assert identity.known is True
        assert client.calls == 1


class Test판정:
    def test_자기_bot_id_면_이봇의_말이다(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient())
        assert identity.is_self({"bot_id": "B_ME"}) is True

    def test_다른봇의_말은_이봇의_말이_아니다(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient())
        assert identity.is_self({"bot_id": "B_OTHER"}) is False

    def test_bot_id_가_없으면_사용자ID로_본다(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient())
        assert identity.is_self({"user": "U_ME"}) is True
        assert identity.is_self({"user": "U_HUMAN"}) is False


class Test신원미확정:
    def test_신원을_모르면_어떤_봇의_말도_이봇의_말로_보지_않는다(self) -> None:
        """Judging by whether `bot_id` is present would count another bot's reply as this bot's.

        Leans toward the direction of misjudgment that has a defense. Treating this bot's
        reply as someone else's is stopped by the jobs table's unique constraint even if
        catch-up tries to re-register it; the opposite direction has nothing stopping it, so
        unanswered mentions are lost.
        """
        identity = SlackBotIdentity(FakeAuthClient(exc=RuntimeError("조회 실패")))
        assert identity.is_self({"bot_id": "B_ANY"}) is False
        assert identity.is_self({"user": "U_HUMAN"}) is False
        assert identity.known is False

    def test_조회가_성공해도_값이_비면_모르는_것이다(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient({"ok": True}))
        assert identity.known is False
        assert identity.is_self({"bot_id": "B_ANY"}) is False

    def test_실패_직후에는_재조회하지_않는다(self) -> None:
        client = FakeAuthClient(exc=RuntimeError("조회 실패"))
        identity = SlackBotIdentity(client, clock=lambda: 0.0, retry_interval_sec=60.0)
        for _ in range(3):
            identity.is_self({"bot_id": "B_ANY"})
        assert client.calls == 1

    def test_실패를_영구히_캐시하지_않는다(self) -> None:
        시각 = [0.0]
        client = FakeAuthClient(exc=RuntimeError("조회 실패"))
        identity = SlackBotIdentity(client, clock=lambda: 시각[0], retry_interval_sec=60.0)
        assert identity.is_self({"bot_id": "B_ME"}) is False

        client.exc = None
        시각[0] = 61.0
        assert identity.is_self({"bot_id": "B_ME"}) is True
        assert identity.is_self({"bot_id": "B_OTHER"}) is False
        assert client.calls == 2

    def test_성공한_뒤에는_다시_조회하지_않는다(self) -> None:
        시각 = [0.0]
        client = FakeAuthClient()
        identity = SlackBotIdentity(client, clock=lambda: 시각[0], retry_interval_sec=60.0)
        identity.is_self({"bot_id": "B_ME"})
        시각[0] = 9999.0
        identity.is_self({"bot_id": "B_ME"})
        assert client.calls == 1


class Test이봇을부른말인가:
    """Mention detection existed in three places and they disagreed.

    Slack may send a mention with a display name as `<@U123|name>`. The code that strips
    mention markup from the body and the code that counts participants accept that form
    with a regex, but the socket event decision and catch-up only checked for the
    `<@U123>` substring. So when Slack sent that form, catch-up could not find the
    mention and the request was lost.
    """

    def test_기본_형태를_잡는다(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient({"user_id": "U_BOT", "bot_id": "B_BOT"}))
        assert identity.is_mentioned("<@U_BOT> 질문입니다")

    def test_표시_이름이_붙은_형태도_잡는다(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient({"user_id": "U_BOT", "bot_id": "B_BOT"}))
        assert identity.is_mentioned("<@U_BOT|마메치> 질문입니다")

    def test_문장_중간에_있어도_잡는다(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient({"user_id": "U_BOT", "bot_id": "B_BOT"}))
        assert identity.is_mentioned("이건 <@U_BOT> 한테 묻는 건데")

    def test_다른_사람을_부른_것은_아니다(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient({"user_id": "U_BOT", "bot_id": "B_BOT"}))
        assert not identity.is_mentioned("<@U_OTHER> 질문입니다")

    def test_ID_가_다른_ID_의_앞부분이어도_잡지_않는다(self) -> None:
        """A substring check would hit `U_BOT` inside `<@U_BOT2>`."""
        identity = SlackBotIdentity(FakeAuthClient({"user_id": "U_BOT", "bot_id": "B_BOT"}))
        assert not identity.is_mentioned("<@U_BOT2> 질문입니다")

    def test_신원을_모르면_부른_것으로_보지_않는다(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient({}))
        assert not identity.is_mentioned("<@U_BOT> 질문입니다")


class 지연하는클라이언트(FakeAuthClient):
    def auth_test(self, **kwargs: Any) -> dict[str, Any]:
        time.sleep(0.3)
        return super().auth_test(**kwargs)


class Test동시조회:
    def test_조회_중에_들어온_판정은_조회가_끝나길_기다린다(self) -> None:
        """With two first events at once, the later thread read an empty identity.

        That dropped a mention made in the bot's name.
        """
        client = 지연하는클라이언트()
        identity = SlackBotIdentity(client)
        결과: list[bool] = []
        앞 = threading.Thread(target=lambda: identity.user_id)
        앞.start()
        time.sleep(0.05)
        뒤 = threading.Thread(target=lambda: 결과.append(identity.is_mentioned("<@U_ME> hi")))
        뒤.start()
        앞.join()
        뒤.join()
        assert 결과 == [True]
        assert client.calls == 1
