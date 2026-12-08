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


class TestIdentityLookup:
    def test_looks_up_just_once(self) -> None:
        client = FakeAuthClient()
        identity = SlackBotIdentity(client)
        identity.is_self({"bot_id": "B_ME"})
        identity.is_self({"user": "U_ME"})
        assert identity.user_id == "U_ME"
        assert identity.bot_id == "B_ME"
        assert client.calls == 1

    def test_the_identity_is_unknown_before_the_lookup(self) -> None:
        client = FakeAuthClient()
        identity = SlackBotIdentity(client)
        assert client.calls == 0
        assert identity.known is True
        assert client.calls == 1


class TestVerdict:
    def test_own_bot_id_means_this_bots_speech(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient())
        assert identity.is_self({"bot_id": "B_ME"}) is True

    def test_another_bots_words_are_not_this_bots_words_compact(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient())
        assert identity.is_self({"bot_id": "B_OTHER"}) is False

    def test_without_bot_id_viewed_as_user_id(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient())
        assert identity.is_self({"user": "U_ME"}) is True
        assert identity.is_self({"user": "U_HUMAN"}) is False


class TestIdentityUnresolved:
    def test_does_not_see_any_bots_words_as_this_bots_words_when_identity_unknown(self) -> None:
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

    def test_when_a_lookup_succeeds_but_the_value_is_blank_it_is_unknown(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient({"ok": True}))
        assert identity.known is False
        assert identity.is_self({"bot_id": "B_ANY"}) is False

    def test_no_requery_right_after_failure(self) -> None:
        client = FakeAuthClient(exc=RuntimeError("조회 실패"))
        identity = SlackBotIdentity(client, clock=lambda: 0.0, retry_interval_sec=60.0)
        for _ in range(3):
            identity.is_self({"bot_id": "B_ANY"})
        assert client.calls == 1

    def test_does_not_cache_failure_permanently(self) -> None:
        clock_time = [0.0]
        client = FakeAuthClient(exc=RuntimeError("조회 실패"))
        identity = SlackBotIdentity(client, clock=lambda: clock_time[0], retry_interval_sec=60.0)
        assert identity.is_self({"bot_id": "B_ME"}) is False

        client.exc = None
        clock_time[0] = 61.0
        assert identity.is_self({"bot_id": "B_ME"}) is True
        assert identity.is_self({"bot_id": "B_OTHER"}) is False
        assert client.calls == 2

    def test_no_lookup_again_after_success(self) -> None:
        clock_time = [0.0]
        client = FakeAuthClient()
        identity = SlackBotIdentity(client, clock=lambda: clock_time[0], retry_interval_sec=60.0)
        identity.is_self({"bot_id": "B_ME"})
        clock_time[0] = 9999.0
        identity.is_self({"bot_id": "B_ME"})
        assert client.calls == 1


class TestWhetherWordsCalledThisBot:
    """Mention detection existed in three places and they disagreed.

    Slack may send a mention with a display name as `<@U123|name>`. The code that strips
    mention markup from the body and the code that counts participants accept that form
    with a regex, but the socket event decision and catch-up only checked for the
    `<@U123>` substring. So when Slack sent that form, catch-up could not find the
    mention and the request was lost.
    """

    def test_picks_up_default_shape(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient({"user_id": "U_BOT", "bot_id": "B_BOT"}))
        assert identity.is_mentioned("<@U_BOT> 질문입니다")

    def test_catches_the_shape_with_a_display_name_attached(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient({"user_id": "U_BOT", "bot_id": "B_BOT"}))
        assert identity.is_mentioned("<@U_BOT|마메치> 질문입니다")

    def test_it_catches_it_even_in_the_middle_of_a_sentence(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient({"user_id": "U_BOT", "bot_id": "B_BOT"}))
        assert identity.is_mentioned("이건 <@U_BOT> 한테 묻는 건데")

    def test_it_did_not_call_another_person(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient({"user_id": "U_BOT", "bot_id": "B_BOT"}))
        assert not identity.is_mentioned("<@U_OTHER> 질문입니다")

    def test_id_that_is_prefix_of_other_id_not_caught(self) -> None:
        """A substring check would hit `U_BOT` inside `<@U_BOT2>`."""
        identity = SlackBotIdentity(FakeAuthClient({"user_id": "U_BOT", "bot_id": "B_BOT"}))
        assert not identity.is_mentioned("<@U_BOT2> 질문입니다")

    def test_does_not_treat_as_called_when_identity_unknown(self) -> None:
        identity = SlackBotIdentity(FakeAuthClient({}))
        assert not identity.is_mentioned("<@U_BOT> 질문입니다")


class delaying_client(FakeAuthClient):
    def auth_test(self, **kwargs: Any) -> dict[str, Any]:
        time.sleep(0.3)
        return super().auth_test(**kwargs)


class TestConcurrentLookup:
    def test_a_verdict_arriving_during_a_lookup_waits_for_the_lookup_to_finish(self) -> None:
        """With two first events at once, the later thread read an empty identity.

        That dropped a mention made in the bot's name.
        """
        client = delaying_client()
        identity = SlackBotIdentity(client)
        result: list[bool] = []
        earlier_thread = threading.Thread(target=lambda: identity.user_id)
        earlier_thread.start()
        time.sleep(0.05)
        later_thread = threading.Thread(target=lambda: result.append(identity.is_mentioned("<@U_ME> hi")))
        later_thread.start()
        earlier_thread.join()
        later_thread.join()
        assert result == [True]
        assert client.calls == 1
