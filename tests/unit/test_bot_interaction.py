from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from identity_support import fake_identity
from slack_sdk.errors import SlackClientError

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.guard.mentions import (
    PeerExchangeLimiter,
    Recipient,
    RecipientResolver,
    calls_other_bot,
    talking_to_peer,
)
from slack_cli_agent.prompt.library import PromptLibrary
from slack_cli_agent.prompt.sections import AskerSection, CompositionContext
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.listener import EventListener
from slack_cli_agent.slack.names import BotUserResolver


def _is_bot(ids: set[str]):
    return lambda uid: uid in ids




class TestOnlyOtherBotsAddressed:
    def test_stays_silent_if_only_two_other_bots_were_called(self) -> None:
        assert calls_other_bot(
            _is_bot({"U0OTHER1", "U0OTHER2"}), "U_BOT", "<@U0OTHER1> <@U0OTHER2> 검토해줘"
        ) is True

    def test_does_not_stay_silent_when_self_also_called(self) -> None:
        assert calls_other_bot(
            _is_bot({"U0OTHER1"}), "U0BOT", "<@U0BOT> <@U0OTHER1> 같이 봐줘"
        ) is False

    def test_does_not_silence_if_only_humans_were_called(self) -> None:
        assert calls_other_bot(_is_bot(set()), "U_BOT", "<@U1> 확인해줘") is False

    def test_nobody_addressed_does_not_stay_silent(self) -> None:
        assert calls_other_bot(_is_bot({"U0OTHER1"}), "U_BOT", "그냥 잡담") is False




class TestFollowUpWordDiscrimination:
    def test_it_is_a_follow_up_when_the_previous_human_utterance_called_another_bot(self) -> None:
        messages = [
            {"ts": "1.0", "user": "U1", "text": "<@U0OTHER> 검토해줘"},
        ]
        assert talking_to_peer(
            messages, is_bot=_is_bot({"U0OTHER"}), self_id="U_BOT"
        ) is True

    def test_it_is_not_a_follow_up_when_the_previous_human_utterance_called_itself(self) -> None:
        messages = [
            {"ts": "1.0", "user": "U1", "text": "<@U0BOT> 검토해줘"},
        ]
        assert talking_to_peer(
            messages, is_bot=_is_bot({"U0OTHER"}), self_id="U0BOT"
        ) is False

    def test_skips_bot_message_and_looks_at_human_words_before_it(self) -> None:
        messages = [
            {"ts": "1.0", "user": "U1", "text": "<@U0OTHER> 검토해줘"},
            {"ts": "1.1", "bot_id": "B_OTHER", "text": "확인할게요"},
        ]
        assert talking_to_peer(
            messages, is_bot=_is_bot({"U0OTHER"}), self_id="U_BOT"
        ) is True

    def test_nobody_addressed_means_not_a_continuation(self) -> None:
        messages = [{"ts": "1.0", "user": "U1", "text": "그냥 잡담"}]
        assert talking_to_peer(
            messages, is_bot=_is_bot({"U0OTHER"}), self_id="U_BOT"
        ) is False

    def test_does_not_look_at_messages_after_upto_ts(self) -> None:
        messages = [
            {"ts": "1.0", "user": "U1", "text": "<@U0OTHER> 검토해줘"},
            {"ts": "2.0", "user": "U1", "text": "그 뒤 잡담"},
        ]
        # upto_ts=1.0 also excludes 1.0 itself (that message is the one being judged).
        assert talking_to_peer(
            messages, is_bot=_is_bot({"U0OTHER"}), self_id="U_BOT", upto_ts="1.0"
        ) is False




class TestPeerExchangeLimiter:
    def test_allows_within_the_limit(self) -> None:
        limiter = PeerExchangeLimiter(limit=3)
        assert limiter.allowed("T1") is True
        assert limiter.allowed("T1") is True
        assert limiter.allowed("T1") is True

    def test_rejects_when_exceeding_the_limit(self) -> None:
        limiter = PeerExchangeLimiter(limit=2)
        assert limiter.allowed("T1") is True
        assert limiter.allowed("T1") is True
        assert limiter.allowed("T1") is False

    def test_other_threads_do_not_interfere_with_each_other(self) -> None:
        limiter = PeerExchangeLimiter(limit=1)
        assert limiter.allowed("T1") is True
        assert limiter.allowed("T2") is True

    def test_resets_when_human_speaks(self) -> None:
        """Without a reset, the limiter stays silent for good after reaching the limit."""
        limiter = PeerExchangeLimiter(limit=1)
        assert limiter.allowed("T1") is True
        assert limiter.allowed("T1") is False

        limiter.reset("T1")

        assert limiter.allowed("T1") is True

    def test_resetting_a_thread_never_reset_is_safe(self) -> None:
        limiter = PeerExchangeLimiter(limit=1)
        limiter.reset("T_NEVER_SEEN")




class _FakeSlackClient:
    def __init__(self, profiles: dict[str, dict[str, Any]] | None = None) -> None:
        self._profiles = profiles or {}
        self.call_count = 0

    def users_info(self, user: str) -> dict[str, Any]:
        self.call_count += 1
        if user not in self._profiles:
            raise SlackClientError("조회 실패")
        return {"user": self._profiles[user]}


class TestBotUserResolverCacheOnlyLookup:
    def test_cache_miss_is_false_without_a_call(self) -> None:
        client = _FakeSlackClient()
        resolver = BotUserResolver(client)

        assert resolver.known("U_UNKNOWN") is False
        assert client.call_count == 0

    def test_empty_user_id_is_false_without_call(self) -> None:
        client = _FakeSlackClient()
        resolver = BotUserResolver(client)

        assert resolver.known("") is False
        assert client.call_count == 0

    def test_reads_the_cache_filled_with_is_bot_as_is(self) -> None:
        client = _FakeSlackClient({"U0REI": {"id": "U0REI", "is_bot": True, "profile": {}, "name": ""}})
        resolver = BotUserResolver(client)

        resolver.is_bot("U0REI")
        client.call_count = 0  # known() must not look up afterwards

        assert resolver.known("U0REI") is True
        assert client.call_count == 0

    def test_reads_cache_confirmed_as_human_as_is(self) -> None:
        client = _FakeSlackClient({"U0TAEL": {"id": "U0TAEL", "is_bot": False, "profile": {}, "name": ""}})
        resolver = BotUserResolver(client)

        resolver.is_bot("U0TAEL")
        client.call_count = 0

        assert resolver.known("U0TAEL") is False
        assert client.call_count == 0




class _ThreadClient:
    def __init__(self, messages: list[dict[str, Any]] | None = None) -> None:
        self._messages = messages or []

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        return {"messages": self._messages}

    def bots_info(self, **kwargs: Any) -> dict[str, Any]:
        raise OSError("bots.info is not available in this fake")


def _registry(tmp_path: Path, entries: dict[str, Any]) -> ChannelRegistry:
    import json

    path = tmp_path / "channels.json"
    path.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    return ChannelRegistry(path)


class TestC26WhetherAnotherBotCalledMe:
    def test_accepts_if_it_called_me(self) -> None:
        listener = EventListener(
            _ThreadClient(), ChannelRegistry(Path("/nonexistent.json")),
            ResponseGate(), identity=fake_identity(),
        )
        event = {"channel": "C1", "bot_id": "B_OTHER", "ts": "1.0", "text": "<@U_BOT> 검토해줘"}
        assert listener.from_app_mention(event) is not None

    def test_does_not_accept_if_it_did_not_call_me(self) -> None:
        listener = EventListener(
            _ThreadClient(), ChannelRegistry(Path("/nonexistent.json")),
            ResponseGate(), identity=fake_identity(),
        )
        event = {"channel": "C1", "bot_id": "B_OTHER", "ts": "1.0", "text": "다른 봇들끼리 하는 말"}
        assert listener.from_app_mention(event) is None

    def test_it_leaves_the_info_log_when_discarding(self, caplog: pytest.LogCaptureFixture) -> None:
        listener = EventListener(
            _ThreadClient(), ChannelRegistry(Path("/nonexistent.json")),
            ResponseGate(), identity=fake_identity(),
        )
        event = {"channel": "C1", "bot_id": "B_OTHER", "ts": "1.0", "text": "다른 봇들끼리 하는 말"}
        with caplog.at_level(logging.INFO):
            assert listener.from_app_mention(event) is None
        record = [r.getMessage() for r in caplog.records if "봇 명의 멘션을 버린다" in r.getMessage()]
        assert len(record) == 1
        assert "C1:1.0" in record[0]
        assert "신원" in record[0]

    def test_accepts_words_called_by_human_as_is(self) -> None:
        listener = EventListener(
            _ThreadClient(), ChannelRegistry(Path("/nonexistent.json")),
            ResponseGate(), identity=fake_identity(),
        )
        event = {"channel": "C1", "user": "U1", "ts": "1.0", "text": "아무 말"}
        assert listener.from_app_mention(event) is not None


class TestE6FourTuple:
    def test_returns_all_four(self, tmp_path: Path) -> None:
        client = _ThreadClient(
            [
                {"ts": "0.9", "bot_id": "B_BOT", "text": "질문입니다"},
            ]
        )
        listener = EventListener(
            client, ChannelRegistry(Path("/nonexistent.json")),
            ResponseGate(), identity=fake_identity(),
        )
        joined, bot_asked, peer_talk, root_self = listener._thread_state("C1", "0.9")
        assert (joined, bot_asked, peer_talk, root_self) == (True, False, False, True)

    def test_a_lookup_failure_makes_all_four_false(self) -> None:
        class _raising_client:
            def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
                raise SlackClientError("레이트리밋")

        listener = EventListener(
            _raising_client(), ChannelRegistry(Path("/nonexistent.json")),
            ResponseGate(), identity=fake_identity(),
        )
        assert listener._thread_state("C1", "1.0") == (False, False, False, False)


class TestC17WiringOmittedNameFollowUp:
    def test_it_does_not_cut_in_when_the_previous_human_utterance_called_another_bot(self, tmp_path: Path) -> None:
        registry = _registry(tmp_path, {"C1": {"answer_unaddressed": True}})
        client = _ThreadClient(
            [
                {"ts": "1.0", "user": "U1", "text": "<@U0EXAMPLEBT> 검토해줘"},
                {"ts": "1.1", "bot_id": "B_BOT", "text": "확인할게요"},
            ]
        )
        listener = EventListener(
            client, registry, ResponseGate(), identity=fake_identity(),
            is_bot=_is_bot({"U0EXAMPLEBT"}),
        )
        event = {
            "channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
            "text": "그거 어떻게 됐어?",
        }
        assert listener.from_message(event) is None

    def test_accepts_follow_up_words_after_bot_asked_back(self, tmp_path: Path) -> None:
        """When bot_asked is true, that follow-up question takes precedence."""
        registry = _registry(tmp_path, {"C1": {"answer_unaddressed": True}})
        client = _ThreadClient(
            [
                {"ts": "1.0", "user": "U1", "text": "<@U0EXAMPLEBT> 검토해줘"},
                {"ts": "1.1", "bot_id": "B_BOT", "text": "지금 반영할까요?"},
            ]
        )
        listener = EventListener(
            client, registry, ResponseGate(), identity=fake_identity(),
            is_bot=_is_bot({"U0EXAMPLEBT"}),
        )
        event = {
            "channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
            "text": "네",
        }
        ctx = listener.from_message(event)
        assert ctx is not None
        assert ctx.unaddressed is True


class TestE7WiringAlwaysRespondWhenAttachmentPresent:
    def test_accepts_attachment_only_even_with_blank_body(self, tmp_path: Path) -> None:
        registry = _registry(tmp_path, {"C1": {"answer_unaddressed": True}})
        client = _ThreadClient([{"ts": "0.9", "bot_id": "B_BOT", "text": "안녕"}])
        listener = EventListener(client, registry, ResponseGate(), identity=fake_identity())
        event = {
            "channel": "C1", "user": "U1", "ts": "1.0", "thread_ts": "0.9",
            "text": "", "files": [{"name": "스샷.png"}],
        }
        ctx = listener.from_message(event)
        assert ctx is not None
        assert ctx.unaddressed is True

    def test_speech_calling_another_participant_is_not_accepted_even_with_an_attachment(self, tmp_path: Path) -> None:
        registry = _registry(tmp_path, {"C1": {"answer_unaddressed": True}})
        client = _ThreadClient([{"ts": "0.9", "bot_id": "B_BOT", "text": "안녕"}])
        listener = EventListener(client, registry, ResponseGate(), identity=fake_identity())
        event = {
            "channel": "C1", "user": "U1", "ts": "1.0", "thread_ts": "0.9",
            "text": "<@U0OTHERPERSON> 봐주세요", "files": [{"name": "스샷.png"}],
        }
        assert listener.from_message(event) is None

    def test_a_thread_not_joined_is_not_accepted_even_with_an_attachment(self, tmp_path: Path) -> None:
        registry = _registry(tmp_path, {"C1": {"answer_unaddressed": True}})
        client = _ThreadClient([{"ts": "0.9", "user": "U1", "text": "그냥 잡담"}])
        listener = EventListener(client, registry, ResponseGate(), identity=fake_identity())
        event = {
            "channel": "C1", "user": "U1", "ts": "1.0", "thread_ts": "0.9",
            "text": "", "files": [{"name": "스샷.png"}],
        }
        assert listener.from_message(event) is None

    def test_even_with_only_interjections_it_is_received_if_there_is_an_attachment(self) -> None:
        gate = ResponseGate()
        assert gate.worth_answering("감사합니다", False, has_files=True) is True

    def test_interjection_without_attachment_is_still_filtered(self) -> None:
        gate = ResponseGate()
        assert gate.worth_answering("감사합니다", False, has_files=False) is False




def _ctx(**overrides: object) -> CompositionContext:
    base: dict[str, object] = {
        "principal": Principal(
            user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False,
        ),
        "library": PromptLibrary(Path("/does/not/exist")),
    }
    base.update(overrides)
    return CompositionContext(**base)  # type: ignore[arg-type]


class TestAskerSectionBotThreeBranches:
    def test_owner_same_as_existing(self) -> None:
        ctx = _ctx(principal=Principal(
            user_id="U_OWNER", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False,
        ))
        note = AskerSection().render(ctx)
        assert "지금 말을 건 사람은 소유자다" in note
        # The owner branch also puts the peer-bot notice line in; this only checks that
        # the bot-speaker branch wording is not mixed in.
        assert "소유자가 운영하는 다른 봇" not in note

    def test_says_not_human_if_bot_asked(self) -> None:
        ctx = _ctx(asker_is_bot=True, asker_name="구치파치", asker_id="U0PEER")
        note = AskerSection().render(ctx)
        assert "구치파치" in note
        assert "사람이 아니라" in note
        assert "<@U0PEER>" in note
        assert "상한" in note

    def test_bot_request_in_delegation_ledger_announces_execution_scope(self) -> None:
        """Keeping the owner-only-execution sentence in a turn the ledger vouches for
        makes the engine refuse despite having execution tools. A bot turn without a
        ledger keeps that sentence."""
        delegated = _ctx(asker_is_bot=True, asker_id="U0PEER", principal=Principal(
            user_id="U0PEER", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False,
            is_controller=True, delegated=True,
        ))
        note = AskerSection().render(delegated)
        assert "위임 원장" in note and "맡은 범위만" in note
        assert "실행 권한은 소유자의 지시에서만" not in note
        plain = AskerSection().render(_ctx(asker_is_bot=True, asker_id="U0PEER"))
        assert "실행 권한은 소유자의 지시에서만" in plain
        for rendered in (note, plain):
            assert rendered.count("사람에게 다시 지시해 달라고 요청하지 않는다") == 1

    def test_delegation_turn_gets_delegation_guidance_even_if_bot_verdict_missing(self) -> None:
        """If the bots_info lookup fails, asker_is_bot becomes false. A delegated turn
        holding execution tools must not get the human-speaker notice without the
        scope-limit notice."""
        ctx = _ctx(asker_is_bot=False, asker_id="U0PEER", principal=Principal(
            user_id="U0PEER", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False,
            is_controller=True, delegated=True,
        ))
        note = AskerSection().render(ctx)
        assert "위임 원장" in note and "권한이 없다고 멈추지 않는다" in note

    def test_same_as_before_if_human_asks(self) -> None:
        ctx = _ctx(asker_is_bot=False, asker_name="홍길동", asker_id="U1")
        note = AskerSection().render(ctx)
        assert "홍길동" in note
        assert "사람이 아니라" not in note

    def test_asker_is_bot_default_is_false(self) -> None:
        ctx = _ctx(asker_name="홍길동", asker_id="U1")
        assert ctx.asker_is_bot is False




class TestRecipientResolver:
    def _resolver(self, bots: set[str]) -> RecipientResolver:
        return RecipientResolver(_is_bot(bots))

    def test_reads_owner_marker(self) -> None:
        body, recipient = self._resolver(set()).resolve(
            "보고 드립니다.\n\n[[RECIPIENT:OWNER]]"
        )
        assert recipient == Recipient("owner")
        assert "[[RECIPIENT" not in body
        assert body == "보고 드립니다."

    def test_reads_asker_marker(self) -> None:
        body, recipient = self._resolver(set()).resolve(
            "확인했습니다.\n\n[[RECIPIENT:ASKER]]", asker_id="U1"
        )
        assert recipient == Recipient("asker")
        assert body == "확인했습니다."

    def test_bot_asker_folds_to_bot_and_forces_leading_mention(self) -> None:
        body, recipient = self._resolver({"U0PEER"}).resolve(
            "동의합니다.\n\n[[RECIPIENT:ASKER]]", asker_id="U0PEER"
        )
        assert recipient == Recipient("bot", "U0PEER")
        assert body == "<@U0PEER> 동의합니다."

    def test_bot_marker_forces_leading_mention(self) -> None:
        body, recipient = self._resolver({"U0PEER"}).resolve(
            "검토 부탁드립니다.\n\n[[RECIPIENT:BOT:U0PEER]]"
        )
        assert recipient == Recipient("bot", "U0PEER")
        assert body == "<@U0PEER> 검토 부탁드립니다."

    def test_body_already_calling_that_bot_makes_no_duplicate_mention(self) -> None:
        body, recipient = self._resolver({"U0PEER"}).resolve(
            "<@U0PEER> 검토 부탁드립니다.\n\n[[RECIPIENT:BOT:U0PEER]]"
        )
        assert recipient == Recipient("bot", "U0PEER")
        assert body == "<@U0PEER> 검토 부탁드립니다."

    def test_bot_marker_not_actual_bot_is_unresolved(self) -> None:
        """Writing a human ID as BOT does not force a mention on the wrong person; the
        recipient is treated as unresolved and the caller blocks the post."""
        _body, recipient = self._resolver(set()).resolve(
            "검토 부탁드립니다.\n\n[[RECIPIENT:BOT:U0HUMAN]]"
        )
        assert recipient is None

    def test_unresolved_when_there_is_no_marker(self) -> None:
        body, recipient = self._resolver(set()).resolve("그냥 답변입니다")
        assert recipient is None
        assert body == "그냥 답변입니다"

    def test_a_following_other_marker_is_preserved(self) -> None:
        body, recipient = self._resolver(set()).resolve(
            "확인했습니다.\n[[RECIPIENT:OWNER]]\n[[NOWATCH]]"
        )
        assert recipient == Recipient("owner")
        assert body == "확인했습니다.\n[[NOWATCH]]"




class TestC19WiringBotRoundTripLimit:
    """Pins that PeerExchangeLimiter really gates the listener path and cuts endless
    bot-to-bot exchange. Unlike the primitive unit tests (TestPeerExchangeLimiter),
    this checks the from_app_mention/from_message wiring itself.
    """

    def _listener(self, limiter: PeerExchangeLimiter) -> EventListener:
        return EventListener(
            _ThreadClient(),
            ChannelRegistry(Path("/nonexistent.json")),
            ResponseGate(),
            identity=fake_identity(),
            peer_limiter=limiter,
        )

    def test_silent_if_bot_mentions_exceed_limit(self) -> None:
        limiter = PeerExchangeLimiter(limit=1)
        listener = self._listener(limiter)
        event = {
            "channel": "C1", "bot_id": "B_OTHER", "ts": "1.0", "thread_ts": "1.0",
            "text": "<@U_BOT> 다시 봐줘",
        }
        assert listener.from_app_mention(event) is not None
        assert listener.from_app_mention(event) is None

    def test_sends_an_admin_notification_only_once_when_first_exceeding_the_limit(self) -> None:
        limiter = PeerExchangeLimiter(limit=1)
        sent: list[tuple[str, int]] = []
        listener = EventListener(
            _ThreadClient(),
            ChannelRegistry(Path("/nonexistent.json")),
            ResponseGate(),
            identity=fake_identity(),
            peer_limiter=limiter,
            peer_limit_notice=lambda ev, lim: sent.append((ev["ts"], lim)),
        )
        event = {
            "channel": "C1", "bot_id": "B_OTHER", "ts": "1.0", "thread_ts": "1.0",
            "text": "<@U_BOT> 다시 봐줘",
        }
        assert listener.from_app_mention(event) is not None
        assert listener.from_app_mention(event) is None
        assert listener.from_app_mention(event) is None
        assert sent == [("1.0", 1)]  # no resend on the second block

    def test_bot_round_trip_limit_resets_when_human_speaks(self) -> None:
        """Without reset wiring, the listener stays silent for good after reaching the limit."""
        limiter = PeerExchangeLimiter(limit=1)
        listener = self._listener(limiter)
        bot_event = {
            "channel": "C1", "bot_id": "B_OTHER", "ts": "1.0", "thread_ts": "1.0",
            "text": "<@U_BOT> 다시",
        }
        assert listener.from_app_mention(bot_event) is not None
        assert listener.from_app_mention(bot_event) is None

        human = {
            "channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0",
            "text": "<@U_BOT> 이어서",
        }
        assert listener.from_app_mention(human) is not None
        assert listener.from_app_mention(bot_event) is not None

    def test_from_message_human_speech_also_resets_limit(self, tmp_path: Path) -> None:
        registry = _registry(tmp_path, {"C1": {"answer_unaddressed": True}})
        client = _ThreadClient([{"ts": "1.0", "bot_id": "B_BOT", "text": "지금 반영할까요?"}])
        limiter = PeerExchangeLimiter(limit=1)
        listener = EventListener(
            client, registry, ResponseGate(), identity=fake_identity(),
            peer_limiter=limiter,
        )
        assert limiter.allowed("1.0") is True
        assert limiter.allowed("1.0") is False

        human = {"channel": "C1", "user": "U1", "ts": "2.0", "thread_ts": "1.0", "text": "네"}
        listener.from_message(human)

        assert limiter.allowed("1.0") is True

    def test_without_limiter_there_is_no_restriction(self) -> None:
        listener = EventListener(
            _ThreadClient(), ChannelRegistry(Path("/nonexistent.json")),
            ResponseGate(), identity=fake_identity(),
        )
        event = {
            "channel": "C1", "bot_id": "B_OTHER", "ts": "1.0", "thread_ts": "1.0",
            "text": "<@U_BOT> 다시",
        }
        for _ in range(10):
            assert listener.from_app_mention(event) is not None
