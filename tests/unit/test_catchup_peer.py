"""Catchup must judge peer-bot requests, rich bodies and other bots' threads exactly as the
live listener does. Otherwise a peer request that arrived before a restart never gets an
answer, and messages the live path deliberately skipped get picked up after the restart.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from identity_support import fake_identity

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.guard.mentions import PeerExchangeLimiter
from slack_cli_agent.observability.notices import NoticeCatalog
from slack_cli_agent.reliability.catchup import CatchupService
from slack_cli_agent.slack.gate import ResponseGate

BOTS = {"UPEERBOT", "UOTHERBOT"}


@dataclass
class _History:
    history: dict[str, list[Mapping[str, Any]] | None] = field(default_factory=dict)
    threads: dict[str, list[Mapping[str, Any]]] = field(default_factory=dict)

    def read_history(self, channel, oldest, limit):
        return self.history.get(channel)

    def read_thread(self, channel, thread_ts, limit, oldest=None):
        return self.threads.get(thread_ts, [])

    def read_full_thread(self, channel, thread_ts, page_size):
        return self.threads.get(thread_ts, [])


def _service(
    history: _History,
    *,
    bot_user_of=lambda _bot_id: "",
    peer_limiter: PeerExchangeLimiter | None = None,
) -> CatchupService:
    return CatchupService(
        history=history,
        gate=ResponseGate(),
        notices=NoticeCatalog(),
        settings=RuntimeSettings(),
        identity=fake_identity(user_id="U_BOT", bot_id="B_BOT"),
        now=lambda: 100_000.0,
        started_at=0.0,
        is_bot=lambda uid: uid in BOTS,
        bot_user_of=bot_user_of,
        peer_limiter=peer_limiter,
    )


def _rich(text: str, *elements: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": list(elements)}]}]


def test_recalls_speech_called_by_other_bot_before_restart() -> None:
    peer = {
        "ts": "99000.0",
        "bot_id": "B_PEER",
        "user": "UPEERBOT",
        "subtype": "bot_message",
        "text": "<@U_BOT> 이 표 검토해 주세요",
    }
    found = _service(_History(history={"C1": [peer]})).find_missed("C1", 3600).value()

    assert [c.ts for c in found] == ["99000.0"]
    assert found[0].user == "UPEERBOT"
    assert found[0].unaddressed is False


def test_a_bot_request_mentioned_only_in_the_rich_body_is_also_picked_up_and_carries_the_body() -> None:
    peer = {
        "ts": "99000.0",
        "bot_id": "B_PEER",
        "user": "UPEERBOT",
        "text": "검토 요청",
        "blocks": _rich(
            "",
            {"type": "user", "user_id": "U_BOT"},
            {"type": "text", "text": " 아래 표의 합계를 확인해 주세요"},
        ),
    }
    found = _service(_History(history={"C1": [peer]})).find_missed("C1", 3600).value()

    assert [c.ts for c in found] == ["99000.0"]
    assert "합계를 확인해 주세요" in found[0].text


def test_also_rehashes_human_rich_body_mention() -> None:
    human = {
        "ts": "99000.0",
        "user": "U1",
        "text": "알림 미리보기",
        "blocks": _rich(
            "",
            {"type": "user", "user_id": "U_BOT"},
            {"type": "text", "text": " 어제 적재 건수 알려줘"},
        ),
    }
    found = _service(_History(history={"C1": [human]})).find_missed("C1", 3600).value()

    assert [c.ts for c in found] == ["99000.0"]
    assert found[0].unaddressed is False


def test_does_not_rehash_words_of_bot_not_called() -> None:
    """Opening peer requests as candidates must not also open peer messages that called nobody."""
    thread: list[Mapping[str, Any]] = [
        {"ts": "98000.0", "user": "U1", "text": "<@U_BOT> 처음", "reactions": [{"name": "white_check_mark"}]},
        {"ts": "98500.0", "bot_id": "B_BOT", "user": "U_BOT", "text": "답했습니다"},
        {"ts": "99000.0", "bot_id": "B_PEER", "user": "UPEERBOT", "text": "제 의견은 이렇습니다?"},
    ]
    history = _History(
        history={"C1": [{**thread[0], "reply_count": 2}]}, threads={"98000.0": thread}
    )

    assert _service(history).find_missed("C1", 3600).value() == []


def test_does_not_repick_bot_request_already_answered() -> None:
    """A peer request already paired with this bot's reply must stay closed."""
    thread: list[Mapping[str, Any]] = [
        {"ts": "98000.0", "bot_id": "B_PEER", "user": "UPEERBOT", "text": "<@U_BOT> 확인 부탁"},
        {"ts": "98500.0", "bot_id": "B_BOT", "user": "U_BOT", "text": "확인했습니다"},
    ]
    history = _History(
        history={"C1": [{**thread[0], "reply_count": 1}]}, threads={"98000.0": thread}
    )

    assert _service(history).find_missed("C1", 3600).value() == []


def test_a_remark_calling_another_bot_in_the_middle_of_a_sentence_is_not_picked_up_again() -> None:
    """Same rule as the live path's calls_other_bot."""
    thread: list[Mapping[str, Any]] = [
        {"ts": "98000.0", "user": "U1", "text": "<@U_BOT> 처음", "reactions": [{"name": "white_check_mark"}]},
        {"ts": "98500.0", "bot_id": "B_BOT", "user": "U_BOT", "text": "답했습니다"},
        {"ts": "99000.0", "user": "U1", "text": "이건 <@UOTHERBOT> 가 확인해 줄래?"},
    ]
    history = _History(
        history={"C1": [{**thread[0], "reply_count": 2}]}, threads={"98000.0": thread}
    )

    assert _service(history).find_missed("C1", 3600).value() == []


def test_does_not_butt_into_a_conversation_continuing_with_another_bot() -> None:
    """If the human last called another bot, the next nameless message belongs to that bot."""
    thread: list[Mapping[str, Any]] = [
        {"ts": "97000.0", "user": "U1", "text": "<@U_BOT> 처음", "reactions": [{"name": "white_check_mark"}]},
        {"ts": "97500.0", "bot_id": "B_BOT", "user": "U_BOT", "text": "답했습니다"},
        {"ts": "98000.0", "user": "U1", "text": "<@UOTHERBOT> 이 결과 어떻게 봐?"},
        {"ts": "98500.0", "bot_id": "B_PEER2", "user": "UOTHERBOT", "text": "이렇게 봅니다"},
        {"ts": "99000.0", "user": "U1", "text": "그럼 원인은 무엇인가요?"},
    ]
    history = _History(
        history={"C1": [{**thread[0], "reply_count": 4}]}, threads={"97000.0": thread}
    )

    assert _service(history).find_missed("C1", 3600).value() == []


def test_a_nameless_continuation_is_picked_up_as_is_if_it_is_not_another_bot_conversation() -> None:
    """The other-bot rule must not widen so far that it drops a human's follow-up."""
    thread: list[Mapping[str, Any]] = [
        {"ts": "97000.0", "user": "U1", "text": "<@U_BOT> 처음", "reactions": [{"name": "white_check_mark"}]},
        {"ts": "97500.0", "bot_id": "B_BOT", "user": "U_BOT", "text": "답했습니다"},
        {"ts": "99000.0", "user": "U1", "text": "그럼 원인은 무엇인가요?"},
    ]
    history = _History(
        history={"C1": [{**thread[0], "reply_count": 2}]}, threads={"97000.0": thread}
    )

    found = _service(history).find_missed("C1", 3600).value()
    assert [c.ts for c in found] == ["99000.0"]


def test_bot_verdict_is_wired_into_app_catchup(tmp_path) -> None:
    """The part can take the argument and still be unwired, making nobody a bot in production."""
    from test_application import FakeSlackClient, write_profile

    from slack_cli_agent.core.application import Application

    app = Application(write_profile(tmp_path), FakeSlackClient())
    assert app._catchup()._is_bot == app._bot_users.is_bot
    assert app._catchup()._bot_user_of == app._bot_users.user_of_bot
    assert app._catchup()._owner_user_id == app._profile.owner_user_id
    # One shared exchange limit: with two, one side answers what the other dropped.
    assert app._catchup()._peer_limiter is app._peer_exchange


def _nameless_peer(ts: str = "99000.0", thread_ts: str | None = None) -> dict[str, Any]:
    """A bot post renamed via chat:write.customize: it carries no `user` field."""
    msg: dict[str, Any] = {
        "ts": ts,
        "bot_id": "B_PEER",
        "subtype": "bot_message",
        "username": "구치파치",
        "text": "<@U_BOT> 이 표 검토해 주세요",
    }
    if thread_ts:
        msg["thread_ts"] = thread_ts
    return msg


def test_bot_post_without_user_finds_the_requester_by_bot_id() -> None:
    """Same bots_info fix-up the live listener applies."""
    service = _service(
        _History(history={"C1": [_nameless_peer()]}),
        bot_user_of=lambda bot_id: "UPEERBOT" if bot_id == "B_PEER" else "",
    )

    found = service.find_missed("C1", 3600).value()

    assert [c.user for c in found] == ["UPEERBOT"]


def test_a_revived_bot_request_keeps_a_bot_label() -> None:
    found = _service(_History(history={"C1": [_nameless_peer()]})).find_missed("C1", 3600).value()

    assert found[0].extra.get("bot_id") == "B_PEER"


def test_human_request_has_no_bot_mark() -> None:
    human = {"ts": "99000.0", "user": "U1", "text": "<@U_BOT> 어제 건수"}
    found = _service(_History(history={"C1": [human]})).find_missed("C1", 3600).value()

    assert "bot_id" not in found[0].extra


def test_catchup_does_not_revive_bot_mention_dropped_past_round_trip_upper_bound() -> None:
    """A mention the live path dropped at the limit carries no marker and still looks unanswered."""
    limiter = PeerExchangeLimiter(limit=1)
    assert limiter.allowed("99000.0")  # the live path already counted one turn
    assert not limiter.allowed("99000.0")  # over the limit, so the live path dropped it
    service = _service(_History(history={"C1": [_nameless_peer()]}), peer_limiter=limiter)

    report = service.sweep(["C1"], 3600)

    assert report.missed == []


def test_bot_request_revived_by_catchup_counts_toward_round_trip_count() -> None:
    limiter = PeerExchangeLimiter(limit=1)
    service = _service(_History(history={"C1": [_nameless_peer()]}), peer_limiter=limiter)

    assert [c.ts for c in service.sweep(["C1"], 3600).missed] == ["99000.0"]
    assert service.sweep(["C1"], 3600).missed == []


def test_limit_is_counted_afresh_if_human_calls_again() -> None:
    """Same reset as the live path: after a human calls the bot, peer requests count afresh."""
    limiter = PeerExchangeLimiter(limit=1)
    limiter.allowed("97000.0")
    limiter.allowed("97000.0")
    thread: list[Mapping[str, Any]] = [
        {"ts": "97000.0", "user": "U1", "text": "<@U_BOT> 처음", "reactions": [{"name": "white_check_mark"}]},
        {"ts": "98000.0", "user": "U1", "text": "<@U_BOT> 다시 봐 줘"},
        _nameless_peer("99000.0", thread_ts="97000.0"),
    ]
    history = _History(history={"C1": [{**thread[0], "reply_count": 2}]}, threads={"97000.0": thread})
    service = _service(history, peer_limiter=limiter)

    assert [c.ts for c in service.sweep(["C1"], 3600).missed] == ["99000.0"]


def test_app_catchup_takes_in_renamed_bot_mention_from_before_restart(tmp_path) -> None:
    """End-to-end over the real wiring, from the Slack fake through app assembly."""
    import time

    from test_application import FakeSlackClient, write_profile

    from slack_cli_agent.core.application import Application

    asked = _nameless_peer(f"{time.time() - 300:.6f}")

    class Client(FakeSlackClient):
        def auth_test(self, **kwargs: Any) -> dict[str, Any]:
            return {"ok": True, "user_id": "U_BOT", "bot_id": "B_BOT"}

        def users_info(self, **kwargs: Any) -> dict[str, Any]:
            return {"user": {"id": kwargs.get("user"), "is_bot": kwargs.get("user") == "UPEERBOT"}}

        def bots_info(self, **kwargs: Any) -> dict[str, Any]:
            return {"bot": {"id": kwargs.get("bot"), "user_id": "UPEERBOT"}}

        def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
            return {"ok": True, "messages": [asked]}

    app = Application(write_profile(tmp_path), Client())

    report = app._catchup().sweep(["C1"], 3600)

    assert [(c.ts, c.user) for c in report.missed] == [(asked["ts"], "UPEERBOT")]
    assert report.missed[0].extra.get("bot_id") == "B_PEER"


def test_does_not_drop_request_without_human_name_even_in_thread_at_upper_bound() -> None:
    """A human speaking in the thread resets the limit in the live path even without a mention.

    The whole batch used to be dropped, leaving the human question unanswered until someone
    called the bot again.
    """
    limiter = PeerExchangeLimiter(limit=1)
    limiter.allowed("97000.0")
    limiter.allowed("97000.0")
    thread: list[Mapping[str, Any]] = [
        {"ts": "97000.0", "user": "U1", "text": "<@U_BOT> 처음", "reactions": [{"name": "white_check_mark"}]},
        {"ts": "97500.0", "bot_id": "B_BOT", "user": "U_BOT", "text": "답했습니다"},
        {"ts": "98000.0", "user": "U1", "text": "그럼 원인은 무엇인가요?"},
        _nameless_peer("99000.0", thread_ts="97000.0"),
    ]
    history = _History(history={"C1": [{**thread[0], "reply_count": 3}]}, threads={"97000.0": thread})
    service = _service(history, peer_limiter=limiter)

    found = service.find_missed("C1", 3600).value()
    assert [c.ts for c in found] == ["98000.0", "99000.0"]
    assert found[0].unaddressed is True

    report = service.sweep(["C1"], 3600)

    # One answer carries the whole thread context, so the human question is answered too.
    assert [c.ts for c in report.missed] == ["99000.0"]
