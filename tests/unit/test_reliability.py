"""Reliability layer: catchup, connection health, watch queue, duplicate defense."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from identity_support import fake_identity

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.result import OutcomeKind
from slack_cli_agent.observability.notices import NoticeCatalog
from slack_cli_agent.reliability.catchup import StuckCause
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.identity import SlackBotIdentity


class TestDeduplicationTracker:
    def test_a_first_seen_combination_is_false(self) -> None:
        from slack_cli_agent.reliability.dedup import DeduplicationTracker

        tracker = DeduplicationTracker()
        assert tracker.already_seen_event("C1", "1.1") is False

    def test_seeing_same_combination_again_is_true(self) -> None:
        from slack_cli_agent.reliability.dedup import DeduplicationTracker

        tracker = DeduplicationTracker()
        tracker.already_seen_event("C1", "1.1")
        assert tracker.already_seen_event("C1", "1.1") is True

    def test_same_ts_in_different_channels_is_distinct(self) -> None:
        from slack_cli_agent.reliability.dedup import DeduplicationTracker

        tracker = DeduplicationTracker()
        tracker.already_seen_event("C1", "1.1")
        assert tracker.already_seen_event("C2", "1.1") is False

    def test_empties_whole_if_upper_bound_exceeded(self) -> None:
        from slack_cli_agent.reliability.dedup import DeduplicationTracker

        tracker = DeduplicationTracker(max_entries=2)
        assert tracker.already_seen_event("C", "1") is False
        assert tracker.already_seen_event("C", "2") is False
        assert tracker.already_seen_event("C", "3") is False
        assert tracker.already_seen_event("C", "1") is False




class TestReactionsOn:
    def test_it_returns_the_reaction_name_set(self) -> None:
        from slack_cli_agent.reliability.catchup import reactions_on

        msg = {"reactions": [{"name": "white_check_mark"}, {"name": "eyes"}]}
        assert reactions_on(msg) == {"eyes", "white_check_mark"}

    def test_without_reactions_it_is_an_empty_set(self) -> None:
        from slack_cli_agent.reliability.catchup import reactions_on

        assert reactions_on({}) == set()


class TestAlreadyHandled:
    @pytest.mark.parametrize(
        "reactions,expected",
        [
            ([{"name": "white_check_mark"}, {"name": "eyes"}], True),
            # zipper_mouth_face is the silence marker: a deliberate no-reply still counts as handled
            ([{"name": "zipper_mouth_face"}], True),
            # eyes means a reply is still in progress, not finished
            ([{"name": "eyes"}], False),
            ([], False),
        ],
    )
    def test_verdict_result(self, reactions: list[dict], expected: bool) -> None:
        from slack_cli_agent.reliability.catchup import already_handled

        assert already_handled({"reactions": reactions}) is expected


class TestUnanswered:
    """Which asked messages in a thread still count as unanswered."""

    @staticmethod
    def _is_self(msg: Mapping[str, Any]) -> bool:
        return msg.get("bot_id") == "B123"

    def test_the_response_of_a_later_request_does_not_bury_an_earlier_request(self) -> None:
        from slack_cli_agent.reliability.catchup import unanswered

        thread = [
            {"ts": "100.0", "user": "U1", "text": "<@U_BOT> 질문1"},
            {"ts": "110.0", "user": "U1", "text": "<@U_BOT> 질문2"},
            {"ts": "120.0", "bot_id": "B123", "text": "답변", "user": "U_BOT"},
        ]
        asked = [thread[0], thread[1]]
        result = unanswered(thread, asked, is_self=self._is_self, is_notice=lambda t: False)
        assert [m["ts"] for m in result] == ["110.0"]

    def test_guidance_text_is_not_counted_as_a_response(self) -> None:
        from slack_cli_agent.reliability.catchup import unanswered

        thread = [
            {"ts": "200.0", "user": "U1", "text": "<@U_BOT> 질문"},
            {
                "ts": "210.0",
                "bot_id": "B123",
                "text": "지금은 재시작 중이에요. 잠시 후 다시 불러주세요.",
                "user": "U_BOT",
            },
        ]
        asked = [thread[0]]
        notices = NoticeCatalog()
        result = unanswered(thread, asked, is_self=self._is_self, is_notice=notices.is_notice)
        assert [m["ts"] for m in result] == ["200.0"]

    def test_consecutive_bot_posts_are_seen_as_one(self) -> None:
        from slack_cli_agent.reliability.catchup import unanswered

        thread = [
            {"ts": "300.0", "user": "U1", "text": "<@U_BOT> 질문A"},
            {"ts": "310.0", "user": "U1", "text": "<@U_BOT> 질문B"},
            {"ts": "320.0", "bot_id": "B123", "text": "답변 파트1", "user": "U_BOT"},
            {"ts": "321.0", "bot_id": "B123", "text": "답변 파트2", "user": "U_BOT"},
        ]
        asked = [thread[0], thread[1]]
        result = unanswered(thread, asked, is_self=self._is_self, is_notice=lambda t: False)
        assert [m["ts"] for m in result] == ["310.0"]

    def test_another_bots_words_do_not_break_the_flow(self) -> None:
        from slack_cli_agent.reliability.catchup import unanswered

        thread = [
            {"ts": "400.0", "user": "U1", "text": "<@U_BOT> 질문"},
            {"ts": "410.0", "bot_id": "B_OTHER", "text": "다른봇 말", "user": "U_OTHER"},
        ]
        asked = [thread[0]]
        result = unanswered(thread, asked, is_self=self._is_self, is_notice=lambda t: False)
        assert [m["ts"] for m in result] == ["400.0"]




@dataclass
class FakeHistoryReader:
    """HistoryReader stub with per-channel responses registered up front."""

    history: dict[str, list[Mapping[str, Any]] | None] = field(default_factory=dict)
    #: None means that thread could not be read to the end.
    threads: dict[str, list[Mapping[str, Any]] | None] = field(default_factory=dict)
    history_calls: list[tuple[str, float, int]] = field(default_factory=list)

    def read_history(self, channel, oldest, limit):
        self.history_calls.append((channel, oldest, limit))
        return self.history.get(channel)

    def read_thread(self, channel, thread_ts, limit):
        return (self.threads.get(thread_ts) or [])[:limit]

    def read_full_thread(self, channel, thread_ts, page_size):
        return self.threads.get(thread_ts, [])


def make_service(
    history: FakeHistoryReader,
    *,
    bot_user_id: str = "U_BOT",
    identity=None,
    settings: RuntimeSettings | None = None,
    now: float = 100_000.0,
    attachments=None,
):
    from slack_cli_agent.reliability.catchup import CatchupService

    return CatchupService(
        history=history,
        gate=ResponseGate(),
        notices=NoticeCatalog(),
        settings=settings or RuntimeSettings(),
        identity=identity or fake_identity(user_id=bot_user_id, bot_id="B123"),
        now=lambda: now,
        started_at=0.0,  # pretend the process booted long ago so the grace window is out of scope
        attachments=attachments,
    )


class TestFindMissed:
    def test_verdict_impossible_when_record_cannot_be_read(self) -> None:
        history = FakeHistoryReader(history={"C1": None})
        service = make_service(history)

        outcome = service.find_missed("C1", window=3600)

        assert outcome.kind is OutcomeKind.UNKNOWN

    def test_it_finds_the_mentioned_utterances_with_no_answer(self) -> None:
        history = FakeHistoryReader(
            history={
                "C1": [
                    {"ts": "99000.0", "user": "U1", "text": "<@U_BOT> 질문"},
                ]
            }
        )
        service = make_service(history)

        outcome = service.find_missed("C1", window=3600)

        assert outcome.is_found
        missed = outcome.value()
        assert [m.ts for m in missed] == ["99000.0"]
        assert missed[0].channel == "C1"
        assert missed[0].thread_ts == "99000.0"

    def test_speech_calling_with_file_attached_is_also_found(self) -> None:
        """Slack tags file uploads with a subtype, so filtering on subtype would drop a real mention."""
        history = FakeHistoryReader(
            history={
                "C1": [
                    {"ts": "99000.0", "user": "U1", "subtype": "file_share", "text": "<@U_BOT> 이거 봐줘"},
                ]
            }
        )
        service = make_service(history)

        outcome = service.find_missed("C1", window=3600)

        assert [m.ts for m in outcome.value()] == ["99000.0"]

    def test_includes_attached_file_as_is(self) -> None:
        """Without this, requests recovered by catchup reach the engine with no attachments."""
        history = FakeHistoryReader(
            history={
                "C1": [
                    {
                        "ts": "99000.0",
                        "user": "U1",
                        "subtype": "file_share",
                        "text": "<@U_BOT> 이거 봐줘",
                        "files": [{"id": "F1", "name": "a.png", "url_private": "https://x/a.png"}],
                    },
                ]
            }
        )
        service = make_service(history)

        missed = service.find_missed("C1", window=3600).value()

        assert [f.get("id") for f in missed[0].files] == ["F1"]

    def test_call_without_body_does_not_search(self) -> None:
        """Ingress asks back on an empty body instead of queueing it, so catchup must match that."""
        history = FakeHistoryReader(
            history={
                "C1": [
                    {"ts": "99000.0", "user": "U1", "text": "<@U_BOT>"},
                ]
            }
        )
        service = make_service(history)

        assert service.find_missed("C1", window=3600).value() == []

    def test_channel_join_notification_is_not_searched_for(self) -> None:
        history = FakeHistoryReader(
            history={
                "C1": [
                    {"ts": "99000.0", "user": "U1", "subtype": "channel_join", "text": "<@U_BOT> 들어옴"},
                ]
            }
        )
        service = make_service(history)

        assert service.find_missed("C1", window=3600).value() == []

    def test_finds_mentions_that_carry_a_display_name(self) -> None:
        """Slack also sends mentions as `<@U123|name>`, which a plain substring check misses."""
        history = FakeHistoryReader(
            history={
                "C1": [
                    {"ts": "99000.0", "user": "U1", "text": "<@U_BOT|마메치> 질문"},
                ]
            }
        )
        service = make_service(history)

        assert [m.ts for m in service.find_missed("C1", window=3600).value()] == ["99000.0"]

    def test_does_not_find_ones_that_called_another_bot(self) -> None:
        """`<@U_BOT2>` contains `U_BOT`, so a plain substring check would match it."""
        history = FakeHistoryReader(
            history={
                "C1": [
                    {"ts": "99000.0", "user": "U1", "text": "<@U_BOT2> 질문"},
                ]
            }
        )
        service = make_service(history)

        assert service.find_missed("C1", window=3600).value() == []

    def test_does_not_find_words_calling_other_participant_even_in_bot_thread(self) -> None:
        """A message addressed to another participant was revived by catchup after realtime skipped it."""
        history = FakeHistoryReader(
            history={
                "C1": [
                    {"ts": "98000.0", "user": "U1", "text": "<@U_BOT> 처음 질문", "reply_count": 2},
                ]
            },
            threads={
                "98000.0": [
                    {
                        "ts": "98000.0",
                        "user": "U1",
                        "text": "<@U_BOT> 처음 질문",
                        "reactions": [{"name": "white_check_mark"}],
                    },
                    {"ts": "98500.0", "bot_id": "B123", "text": "답했습니다"},
                    {"ts": "99000.0", "user": "U1", "text": "<@U_BOT2> 리뷰해주세요"},
                ]
            },
        )
        service = make_service(history)

        assert service.find_missed("C1", window=3600).value() == []

    def test_reports_as_unjudgeable_when_identity_unknown(self) -> None:
        """Reporting "nothing missed" when identity lookup failed would drop the window from retry."""

        class lookup_failure:
            def auth_test(self, **kwargs):
                raise RuntimeError("슬랙에 못 닿는다")

        history = FakeHistoryReader(
            history={
                "C1": [
                    {"ts": "99000.0", "user": "U1", "text": "<@U_BOT> 질문"},
                ]
            }
        )
        service = make_service(history, identity=SlackBotIdentity(lookup_failure()))

        assert service.find_missed("C1", window=3600).kind is OutcomeKind.UNKNOWN

    def test_undeterminable_channel_remains_in_list_to_review_again(self) -> None:
        class lookup_failure:
            def auth_test(self, **kwargs):
                raise RuntimeError("슬랙에 못 닿는다")

        history = FakeHistoryReader(history={"C1": []})
        service = make_service(history, identity=SlackBotIdentity(lookup_failure()))

        report = service.sweep(["C1"], window=3600)

        assert report.unchecked_channels == ["C1"]

    def test_unreadable_thread_to_the_end_stays_in_review_list_as_unjudgeable(self) -> None:
        """A failed page or a page cap is not "nothing missed", or long-thread mentions never get recovered."""
        history = FakeHistoryReader(
            history={
                "C1": [
                    {"ts": "98000.0", "user": "U1", "text": "<@U_BOT> 질문", "reply_count": 600},
                ]
            },
            threads={"98000.0": None},
        )
        service = make_service(history)

        assert service.find_missed("C1", window=3600).kind is OutcomeKind.UNKNOWN
        assert service.sweep(["C1"], window=3600).unchecked_channels == ["C1"]

    def test_a_call_to_another_bot_in_the_same_channel_is_collected_even_with_an_unreadable_thread(self) -> None:
        """One unreadable thread must not discard recovery for the rest of the channel."""
        history = FakeHistoryReader(
            history={
                "C1": [
                    {"ts": "98000.0", "user": "U1", "text": "<@U_BOT> 긴 스레드", "reply_count": 600},
                    {"ts": "98500.0", "user": "U2", "text": "<@U_BOT> 다른 스레드", "reply_count": 1},
                    {"ts": "99000.0", "user": "U3", "text": "<@U_BOT> 최상위 질문"},
                ]
            },
            threads={
                "98000.0": None,
                "98500.0": [
                    {"ts": "98500.0", "user": "U2", "text": "<@U_BOT> 다른 스레드"},
                    {"ts": "98600.0", "user": "U2", "thread_ts": "98500.0", "text": "<@U_BOT> 아직 답 없나"},
                ],
            },
        )
        service = make_service(history)

        report = service.sweep(["C1"], window=3600)

        assert sorted(c.ts for c in report.missed) == ["98600.0", "99000.0"]
        assert report.unchecked_channels == ["C1"]

    def test_recalls_call_outside_thread_that_could_not_be_read_on_retry_too(self) -> None:
        history = FakeHistoryReader(history={"C1": None})
        now = 100_000.0
        service = make_service(history, now=now)
        service.sweep(["C1"], window=3600)

        history.history["C1"] = [
            {"ts": "98000.0", "user": "U1", "text": "<@U_BOT> 긴 스레드", "reply_count": 600},
            {"ts": "99000.0", "user": "U3", "text": "<@U_BOT> 최상위 질문"},
        ]
        history.threads["98000.0"] = None
        service._now = lambda: now + 31  # type: ignore[attr-defined]

        statuses = service.retry_pending()

        assert len(statuses) == 1
        assert [m.ts for m in statuses[0].missed] == ["99000.0"]
        assert statuses[0].alert is False
        assert statuses[0].cause == StuckCause.UNREADABLE_THREAD
        assert statuses[0].unreadable_threads == 1
        assert "C1" in service._pending  # type: ignore[attr-defined]

    def test_already_answered_marker_makes_it_drop_out(self) -> None:
        history = FakeHistoryReader(
            history={
                "C1": [
                    {
                        "ts": "99000.0",
                        "user": "U1",
                        "text": "<@U_BOT> 질문",
                        "reactions": [{"name": "white_check_mark"}],
                    },
                ]
            }
        )
        service = make_service(history)

        outcome = service.find_missed("C1", window=3600)

        assert outcome.value() == []

    def test_fresh_message_within_grace_time_is_not_yet_target(self) -> None:
        settings = RuntimeSettings(catchup_grace_sec=120)
        now = 100_000.0
        history = FakeHistoryReader(
            history={
                "C1": [
                    {"ts": f"{now - 10:.6f}", "user": "U1", "text": "<@U_BOT> 방금 질문"},
                ]
            }
        )
        # started_at before now satisfies the "arrived after this process booted" condition
        from slack_cli_agent.reliability.catchup import CatchupService

        service = CatchupService(
            history=history,
            gate=ResponseGate(),
            notices=NoticeCatalog(),
            settings=settings,
            identity=fake_identity(user_id="U_BOT", bot_id="B123"),
            now=lambda: now,
            started_at=now - 3600,
        )

        outcome = service.find_missed("C1", window=3600)

        assert outcome.value() == []

    def test_finds_thread_replies_too(self) -> None:
        history = FakeHistoryReader(
            history={
                "C1": [
                    {
                        "ts": "99000.0",
                        "thread_ts": "99000.0",
                        "reply_count": 1,
                        "latest_reply": "99005.0",
                        "user": "U1",
                        "text": "부모 글",
                    },
                ]
            },
            threads={
                "99000.0": [
                    {"ts": "99000.0", "user": "U1", "text": "부모 글"},
                    {"ts": "99005.0", "user": "U1", "text": "<@U_BOT> 스레드 답글 질문"},
                ]
            },
        )
        service = make_service(history)

        outcome = service.find_missed("C1", window=3600)

        assert [m.ts for m in outcome.value()] == ["99005.0"]

    def test_thread_reply_also_sent_to_channel_is_searched_only_once(self) -> None:
        """Slack returns a thread_broadcast reply in both channel history and thread replies with the same ts."""
        broadcast = {
            "ts": "99005.0",
            "thread_ts": "99000.0",
            "subtype": "thread_broadcast",
            "user": "U1",
            "text": "<@U_BOT> 채널에도 보낸 질문",
        }
        history = FakeHistoryReader(
            history={
                "C1": [
                    {
                        "ts": "99000.0",
                        "thread_ts": "99000.0",
                        "reply_count": 1,
                        "latest_reply": "99005.0",
                        "user": "U1",
                        "text": "부모 글",
                    },
                    dict(broadcast),
                ]
            },
            threads={
                "99000.0": [
                    {"ts": "99000.0", "user": "U1", "text": "부모 글"},
                    dict(broadcast),
                ]
            },
        )
        service = make_service(history)

        missed = service.find_missed("C1", window=3600).value()

        assert [(m.ts, m.thread_ts) for m in missed] == [("99005.0", "99000.0")]

    def test_continuing_a_thread_already_answered_without_a_direct_call_is_unaddressed(self) -> None:
        """Leaving unaddressed at its default drops SilenceRuleSection from these requests."""
        history = FakeHistoryReader(
            history={
                "C1": [{
                    "ts": "99000.0", "thread_ts": "99000.0", "reply_count": 2,
                    "latest_reply": "99010.0", "user": "U1", "text": "<@U_BOT> 질문",
                }]
            },
            threads={
                "99000.0": [
                    {"ts": "99000.0", "user": "U1", "text": "<@U_BOT> 질문"},
                    {"ts": "99005.0", "user": "U_BOT", "bot_id": "B123", "text": "답변입니다"},
                    {"ts": "99010.0", "user": "U1", "text": "다음 단계도 알려줘"},
                ]
            },
        )
        service = make_service(history)

        outcome = service.find_missed("C1", window=3600)

        ctx = outcome.value()[0]
        assert ctx.ts == "99010.0"
        assert ctx.unaddressed is True

    def test_a_directly_called_utterance_is_not_unaddressed(self) -> None:
        history = FakeHistoryReader(
            history={"C1": [{"ts": "99000.0", "user": "U1", "text": "<@U_BOT> 질문"}]}
        )
        service = make_service(history)

        outcome = service.find_missed("C1", window=3600)

        assert outcome.value()[0].unaddressed is False


class TestSweep:
    def test_when_a_thread_has_several_only_the_latest_remains_as_the_representative(self) -> None:
        history = FakeHistoryReader(
            history={
                "C1": [
                    {
                        "ts": "99000.0",
                        "thread_ts": "99000.0",
                        "reply_count": 1,
                        "latest_reply": "99010.0",
                        "user": "U1",
                        "text": "<@U_BOT> 1",
                    },
                ]
            },
            threads={
                "99000.0": [
                    {"ts": "99000.0", "user": "U1", "text": "<@U_BOT> 1"},
                    {"ts": "99010.0", "user": "U1", "text": "<@U_BOT> 2"},
                ]
            },
        )
        service = make_service(history)

        report = service.sweep(["C1"], window=3600)

        assert [c.ts for c in report.missed] == ["99010.0"]
        assert [c.ts for c in report.skipped] == ["99000.0"]
        assert report.missed[0].late is True

    def test_the_representative_item_gets_a_marker_saying_it_was_late(self) -> None:
        history = FakeHistoryReader(
            history={"C1": [{"ts": "99000.0", "user": "U1", "text": "<@U_BOT> 질문"}]}
        )
        service = make_service(history)

        report = service.sweep(["C1"], window=3600)

        assert report.missed[0].late is True

    def test_a_channel_whose_lookup_failed_stays_on_the_list_to_look_at_again(self) -> None:
        history = FakeHistoryReader(history={"C1": None})
        service = make_service(history)

        report = service.sweep(["C1"], window=3600)

        assert report.unchecked_channels == ["C1"]
        assert report.missed == []

    def test_a_candidate_not_picked_as_representative_gets_no_attachment(self) -> None:
        """Downloading per candidate would fetch attachments for messages the representative pick discards."""

        class SpyAttachmentStore:
            def __init__(self) -> None:
                self.calls: list[str] = []

            def download(self, event: Mapping[str, Any]) -> tuple[tuple[dict[str, Any], ...], int]:
                self.calls.append(str(event.get("ts")))
                return tuple(event.get("files") or ()), 0

        history = FakeHistoryReader(
            history={
                "C1": [
                    {
                        "ts": "99000.0",
                        "thread_ts": "99000.0",
                        "reply_count": 1,
                        "latest_reply": "99010.0",
                        "user": "U1",
                        "text": "<@U_BOT> 1",
                        "files": [{"id": "F1", "name": "a.png", "url_private": "https://x/a.png"}],
                    },
                ]
            },
            threads={
                "99000.0": [
                    {
                        "ts": "99000.0",
                        "user": "U1",
                        "text": "<@U_BOT> 1",
                        "files": [{"id": "F1", "name": "a.png", "url_private": "https://x/a.png"}],
                    },
                    {
                        "ts": "99010.0",
                        "user": "U1",
                        "text": "<@U_BOT> 2",
                        "files": [{"id": "F2", "name": "b.png", "url_private": "https://x/b.png"}],
                    },
                ]
            },
        )
        attachments = SpyAttachmentStore()
        service = make_service(history, attachments=attachments)

        report = service.sweep(["C1"], window=3600)

        assert [c.ts for c in report.missed] == ["99010.0"]
        assert [c.ts for c in report.skipped] == ["99000.0"]
        assert attachments.calls == ["99010.0"]


class TestRetryPending:
    def test_channel_still_within_grace_is_not_checked_again(self) -> None:
        history = FakeHistoryReader(history={"C1": None})
        now = 1000.0
        service = make_service(history, now=now)
        service.sweep(["C1"], window=3600)

        # the first retry backoff has not elapsed yet
        statuses = service.retry_pending()

        assert statuses == []

    def test_after_grace_looks_again_and_returns_if_found(self) -> None:
        history = FakeHistoryReader(history={"C1": None})
        now = 1000.0
        service = make_service(history, now=now)
        service.sweep(["C1"], window=3600)

        # ts sits outside the grace window; a just-arrived message may still be in flight
        history.history["C1"] = [
            {"ts": "800.0", "user": "U1", "text": "<@U_BOT> 질문"}
        ]
        # push the clock past the first retry backoff
        service._now = lambda: now + 31  # type: ignore[attr-defined]

        statuses = service.retry_pending()

        assert len(statuses) == 1
        assert statuses[0].channel == "C1"
        assert [m.ts for m in statuses[0].missed] == ["800.0"]

    def test_leaves_empty_record_as_reason_when_record_keeps_being_empty(self) -> None:
        history = FakeHistoryReader(history={"C1": None})
        now = 1000.0
        service = make_service(history, now=now)
        service.sweep(["C1"], window=3600)
        service._now = lambda: now + 31  # type: ignore[attr-defined]

        statuses = service.retry_pending()

        assert [(s.cause, s.unreadable_threads) for s in statuses] == [(StuckCause.EMPTY_HISTORY, 0)]

    def test_leaves_unconfirmed_identity_as_reason_when_identity_unknown(self) -> None:
        class lookup_failure:
            def auth_test(self, **kwargs):
                raise RuntimeError("슬랙에 못 닿는다")

        history = FakeHistoryReader(history={"C1": []})
        now = 1000.0
        service = make_service(history, now=now, identity=SlackBotIdentity(lookup_failure()))
        service.sweep(["C1"], window=3600)
        service._now = lambda: now + 31  # type: ignore[attr-defined]

        statuses = service.retry_pending()

        assert [s.cause for s in statuses] == [StuckCause.UNKNOWN_IDENTITY]




class TestSocketErrorWatch:
    def test_error_phrases_are_tallied(self) -> None:
        from slack_cli_agent.reliability.health import SocketErrorWatch

        watch = SocketErrorWatch(now=lambda: 100.0)
        record = logging.LogRecord(
            "slack_bolt", logging.ERROR, __file__, 1, "on_error invoked", None, None
        )
        watch.emit(record)
        assert watch.recent_errors(window=10) == 1

    def test_counts_reconnection_phrase_separately(self) -> None:
        from slack_cli_agent.reliability.health import SocketErrorWatch

        watch = SocketErrorWatch(now=lambda: 100.0)
        record = logging.LogRecord(
            "slack_sdk.socket_mode",
            logging.INFO,
            __file__,
            1,
            "A new session has been established",
            None,
            None,
        )
        watch.emit(record)
        assert watch.recent_reconnects(window=10) == 1
        assert watch.recent_errors(window=10) == 0

    def test_an_unrelated_phrase_is_not_counted(self) -> None:
        from slack_cli_agent.reliability.health import SocketErrorWatch

        watch = SocketErrorWatch(now=lambda: 100.0)
        record = logging.LogRecord(
            "slack_bolt", logging.INFO, __file__, 1, "그냥 정보 로그", None, None
        )
        watch.emit(record)
        assert watch.recent_errors(window=10) == 0
        assert watch.recent_reconnects(window=10) == 0

    def test_records_outside_the_window_are_not_counted(self) -> None:
        from slack_cli_agent.reliability.health import SocketErrorWatch

        clock = {"t": 0.0}
        watch = SocketErrorWatch(now=lambda: clock["t"])
        record = logging.LogRecord(
            "slack_bolt", logging.ERROR, __file__, 1, "Failed to connect", None, None
        )
        watch.emit(record)
        clock["t"] = 1000.0
        assert watch.recent_errors(window=180) == 0

    def test_emptied_with_clear(self) -> None:
        from slack_cli_agent.reliability.health import SocketErrorWatch

        watch = SocketErrorWatch(now=lambda: 100.0)
        watch.emit(
            logging.LogRecord(
                "x", logging.ERROR, __file__, 1, "on_error invoked", None, None
            )
        )
        watch.clear()
        assert watch.recent_errors(window=10) == 0


@dataclass
class RestartSpy:
    reasons: list[str] = field(default_factory=list)

    def __call__(self, reason: str) -> None:
        self.reasons.append(reason)


class TestHealthMonitor:
    def test_unreachable_returns_down(self) -> None:
        from slack_cli_agent.reliability.health import (
            HealthEventKind,
            HealthMonitor,
            SocketErrorWatch,
        )

        monitor = HealthMonitor(
            watch=SocketErrorWatch(),
            reachable=lambda: False,
            restart=RestartSpy(),
            settings=RuntimeSettings(),
        )
        event = monitor.check()
        assert event.kind is HealthEventKind.DOWN

    def test_returns_recovered_after_reconnecting_and_measures_the_disconnected_time(self) -> None:
        from slack_cli_agent.reliability.health import (
            HealthEventKind,
            HealthMonitor,
            SocketErrorWatch,
        )

        clock = {"t": 0.0}
        reachable = {"ok": False}
        monitor = HealthMonitor(
            watch=SocketErrorWatch(now=lambda: clock["t"]),
            reachable=lambda: reachable["ok"],
            restart=RestartSpy(),
            settings=RuntimeSettings(),
            now=lambda: clock["t"],
        )
        monitor.check()  # DOWN, down_since = 0
        clock["t"] = 90.0
        reachable["ok"] = True

        event = monitor.check()

        assert event.kind is HealthEventKind.RECOVERED
        assert event.outage_sec == 90.0

    def test_restarts_when_reconnection_upper_bound_exceeded(self) -> None:
        from slack_cli_agent.reliability.health import (
            HealthEventKind,
            HealthMonitor,
            SocketErrorWatch,
        )

        clock = {"t": 0.0}
        watch = SocketErrorWatch(now=lambda: clock["t"])
        for _ in range(4):
            watch.emit(
                logging.LogRecord(
                    "x", logging.INFO, __file__, 1,
                    "A new session has been established", None, None,
                )
            )
        spy = RestartSpy()
        monitor = HealthMonitor(
            watch=watch,
            reachable=lambda: True,
            restart=spy,
            settings=RuntimeSettings(socket_reconnect_limit=4),
            now=lambda: clock["t"],
        )

        event = monitor.check()

        assert event.kind is HealthEventKind.RESTARTED
        assert len(spy.reasons) == 1
        assert "4" in spy.reasons[0]

    def test_runs_as_is_when_reconnection_below_upper_bound(self) -> None:
        from slack_cli_agent.reliability.health import (
            HealthEventKind,
            HealthMonitor,
            SocketErrorWatch,
        )

        monitor = HealthMonitor(
            watch=SocketErrorWatch(),
            reachable=lambda: True,
            restart=RestartSpy(),
            settings=RuntimeSettings(),
        )
        event = monitor.check()
        assert event.kind is HealthEventKind.OK

    def test_restarts_even_when_error_upper_bound_exceeded(self) -> None:
        from slack_cli_agent.reliability.health import (
            HealthEventKind,
            HealthMonitor,
            SocketErrorWatch,
        )

        clock = {"t": 0.0}
        watch = SocketErrorWatch(now=lambda: clock["t"])
        for _ in range(8):
            watch.emit(
                logging.LogRecord(
                    "x", logging.ERROR, __file__, 1, "Failed to send", None, None
                )
            )
        spy = RestartSpy()
        monitor = HealthMonitor(
            watch=watch,
            reachable=lambda: True,
            restart=spy,
            settings=RuntimeSettings(socket_error_limit=8),
            now=lambda: clock["t"],
        )

        event = monitor.check()

        assert event.kind is HealthEventKind.RESTARTED




@dataclass
class Clock:
    t: float = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def watch_queue(database, clock: Clock):
    from slack_cli_agent.reliability.watchjobs import WatchJobQueue

    return WatchJobQueue(database, now=clock)


class TestWatchJobQueue:
    def test_registering_returns_an_id(self, watch_queue) -> None:
        job_id = watch_queue.enqueue("C1", "T1", "배포 결과 확인")
        assert isinstance(job_id, int)

    def test_a_just_registered_one_is_not_a_target_before_the_grace_period(self, watch_queue) -> None:
        watch_queue.enqueue("C1", "T1", "확인")
        due = watch_queue.due(now=1000.0, min_gap=300)
        assert due == []

    def test_after_grace_it_is_confirm_target(self, watch_queue) -> None:
        watch_queue.enqueue("C1", "T1", "확인")
        due = watch_queue.due(now=1000.0 + 301, min_gap=300)
        assert len(due) == 1
        assert due[0].condition == "확인"

    def test_does_not_appear_again_until_the_next_grace_if_last_run_is_updated_after_confirmation(
        self, watch_queue
    ) -> None:
        job_id = watch_queue.enqueue("C1", "T1", "확인")
        watch_queue.mark_checked(job_id, at=1000.0)
        assert watch_queue.due(now=1200.0, min_gap=300) == []
        assert len(watch_queue.due(now=1301.0, min_gap=300)) == 1

    def test_marking_as_done_drops_it_from_target(self, watch_queue) -> None:
        job_id = watch_queue.enqueue("C1", "T1", "확인")
        watch_queue.mark_done(job_id)
        assert watch_queue.due(now=2000.0, min_gap=300) == []

    def test_registered_item_remains_after_restart(self, database, clock: Clock) -> None:
        from slack_cli_agent.reliability.watchjobs import WatchJobQueue

        WatchJobQueue(database, now=clock).enqueue("C1", "T1", "확인")
        again = WatchJobQueue(database, now=clock)
        assert len(again.due(now=2000.0, min_gap=300)) == 1

    def test_picks_out_items_older_than_24_hours(self, watch_queue) -> None:
        job_id = watch_queue.enqueue("C1", "T1", "확인")
        expired = watch_queue.expired(now=1000.0 + 24 * 3600 + 1, max_age=24 * 3600)
        assert [j.id for j in expired] == [job_id]

    def test_done_item_is_absent_from_expiry_list_too(self, watch_queue) -> None:
        job_id = watch_queue.enqueue("C1", "T1", "확인")
        watch_queue.mark_done(job_id)
        expired = watch_queue.expired(now=1000.0 + 24 * 3600 + 1, max_age=24 * 3600)
        assert expired == []


class TestSocketErrorWatchHistoryLookup:

    def test_gives_error_clock_time_list(self) -> None:
        from slack_cli_agent.reliability.health import SocketErrorWatch

        clock = {"now": 100.0}
        watch = SocketErrorWatch(now=lambda: clock["now"])
        watch.emit(logging.LogRecord("x", logging.ERROR, "f", 1, "on_error invoked", None, None))
        assert list(watch.error_timestamps()) == [100.0]

    def test_reconnect_clock_time_list_is_returned(self) -> None:
        from slack_cli_agent.reliability.health import SocketErrorWatch

        clock = {"now": 100.0}
        watch = SocketErrorWatch(now=lambda: clock["now"])
        watch.emit(logging.LogRecord("x", logging.INFO, "f", 1, "A new session has been established", None, None))
        assert list(watch.reconnect_timestamps()) == [100.0]


class TestWatchJobQueueOpenCount:

    def test_counts_only_unfinished_ones(self, watch_queue) -> None:
        first = watch_queue.enqueue("C1", "T1", "조건1")
        watch_queue.enqueue("C1", "T2", "조건2")
        watch_queue.mark_done(first)
        assert watch_queue.open_count() == 1


class TestSelfRestart:
    """A process alive with a dead socket receives no events; exit so the supervisor relaunches it."""

    def test_exits_with_nonzero_code(self) -> None:
        from slack_cli_agent.reliability.health import SelfRestarter

        outgoing_code: list[int] = []
        SelfRestarter(exit_process=outgoing_code.append)("소켓 오류 9건")
        assert outgoing_code == [1]

    def test_announces_the_reason_before_leaving(self) -> None:
        from slack_cli_agent.reliability.health import SelfRestarter

        notified_item: list[str] = []
        outgoing_code: list[int] = []
        SelfRestarter(notify=notified_item.append, exit_process=outgoing_code.append)("소켓 오류 9건")
        assert notified_item and "소켓 오류 9건" in notified_item[0]
        assert outgoing_code == [1]

    def test_goes_out_even_if_notification_fails(self) -> None:
        from slack_cli_agent.reliability.health import SelfRestarter

        def boom(text: str) -> None:
            raise RuntimeError("발송 실패")

        outgoing_code: list[int] = []
        SelfRestarter(notify=boom, exit_process=outgoing_code.append)("소켓 오류 9건")
        assert outgoing_code == [1]

    def test_waits_for_in_progress_requests_to_finish(self) -> None:
        from slack_cli_agent.reliability.health import SelfRestarter

        remaining_count = [2, 1, 0]
        waited_time: list[float] = []
        outgoing_code: list[int] = []
        SelfRestarter(
            inflight_count=lambda: remaining_count.pop(0) if remaining_count else 0,
            sleep=waited_time.append,
            exit_process=outgoing_code.append,
        )("소켓 오류 9건")
        assert waited_time and outgoing_code == [1]

    def test_does_not_wait_indefinitely_for_it_to_finish(self) -> None:
        from slack_cli_agent.reliability.health import SelfRestarter

        waited_time: list[float] = []
        outgoing_code: list[int] = []
        SelfRestarter(
            inflight_count=lambda: 1,
            sleep=waited_time.append,
            grace_sec=2.0,
            exit_process=outgoing_code.append,
        )("소켓 오류 9건")
        assert sum(waited_time) <= 2.0
        assert outgoing_code == [1]


class TestRetryAlsoKeepsOnlyRepresentativeItem:

    @staticmethod
    def many_records_in_one_thread() -> FakeHistoryReader:
        return FakeHistoryReader(
            history={
                "C1": [
                    {"ts": "99000.0", "thread_ts": "99000.0", "user": "U1", "text": "<@U_BOT> 첫 물음"},
                    {"ts": "99001.0", "thread_ts": "99000.0", "user": "U1", "text": "<@U_BOT> 두 번째"},
                    {"ts": "99002.0", "thread_ts": "99000.0", "user": "U1", "text": "<@U_BOT> 세 번째"},
                ]
            },
            threads={
                "99000.0": [
                    {"ts": "99000.0", "user": "U1", "text": "<@U_BOT> 첫 물음"},
                    {"ts": "99001.0", "user": "U1", "text": "<@U_BOT> 두 번째"},
                    {"ts": "99002.0", "user": "U1", "text": "<@U_BOT> 세 번째"},
                ]
            },
        )

    def test_a_normal_catchup_keeps_only_one_representative(self) -> None:
        service = make_service(self.many_records_in_one_thread())
        report = service.sweep(["C1"], window=3600)
        assert [m.ts for m in report.missed] == ["99002.0"]

    def test_retry_also_leaves_only_one_representative(self) -> None:
        history = FakeHistoryReader(history={"C1": None})
        service = make_service(history)
        assert service.sweep(["C1"], window=3600).unchecked_channels == ["C1"]

        recovered_item = self.many_records_in_one_thread()
        service._history = recovered_item  # type: ignore[attr-defined]
        service._now = lambda: 100_030.0 + 1  # type: ignore[attr-defined]

        statuses = service.retry_pending()

        assert [s.channel for s in statuses] == ["C1"]
        assert [m.ts for m in statuses[0].missed] == ["99002.0"]

    def test_marker_attached_that_what_retry_found_was_also_late(self) -> None:
        history = FakeHistoryReader(history={"C1": None})
        service = make_service(history)
        service.sweep(["C1"], window=3600)
        service._history = self.many_records_in_one_thread()  # type: ignore[attr-defined]
        service._now = lambda: 100_030.0 + 1  # type: ignore[attr-defined]

        statuses = service.retry_pending()

        assert statuses[0].missed[0].late

    def test_retry_also_receives_attachment_only_from_representative(self) -> None:
        """retry_pending() must route through _pick_representatives like sweep(), fetching attachments only for the
        representative.
        """

        class SpyAttachmentStore:
            def __init__(self) -> None:
                self.calls: list[str] = []

            def download(self, event: Mapping[str, Any]) -> tuple[tuple[dict[str, Any], ...], int]:
                self.calls.append(str(event.get("ts")))
                return tuple(event.get("files") or ()), 0

        history = FakeHistoryReader(
            history={
                "C1": [
                    {
                        "ts": "99000.0",
                        "thread_ts": "99000.0",
                        "reply_count": 1,
                        "latest_reply": "99001.0",
                        "user": "U1",
                        "text": "<@U_BOT> 첫 물음",
                    },
                ]
            },
            threads={
                "99000.0": [
                    {
                        "ts": "99000.0",
                        "user": "U1",
                        "text": "<@U_BOT> 첫 물음",
                        "files": [{"id": "F1", "name": "a.png", "url_private": "https://x/a.png"}],
                    },
                    {
                        "ts": "99001.0",
                        "user": "U1",
                        "text": "<@U_BOT> 두 번째",
                        "files": [{"id": "F2", "name": "b.png", "url_private": "https://x/b.png"}],
                    },
                ]
            },
        )
        attachments = SpyAttachmentStore()
        service = make_service(FakeHistoryReader(history={"C1": None}), attachments=attachments)
        service.sweep(["C1"], window=3600)
        service._history = history  # type: ignore[attr-defined]
        service._now = lambda: 100_030.0 + 1  # type: ignore[attr-defined]

        statuses = service.retry_pending()

        assert [m.ts for m in statuses[0].missed] == ["99001.0"]
        assert attachments.calls == ["99001.0"]


class TestCatchupBodyMadeSameAsRealtime:
    """Catch-up bypasses ingress, so its body must be normalized to match the same text received live."""

    def _body(self, text: str) -> str:
        history = FakeHistoryReader(history={"C1": [{"ts": "99000.0", "user": "U1", "text": text}]})
        outcome = make_service(history).find_missed("C1", window=3600)
        return outcome.value()[0].text

    def test_removes_bot_own_mention(self) -> None:
        assert self._body("<@U_BOT> 질문") == "질문"

    def test_keeps_a_mention_that_called_someone_else(self) -> None:
        assert self._body("<@U_BOT> <@U9> 에게 물어봐") == "<@U9> 에게 물어봐"


class TestCatchupAlsoDownloadsAttachments:
    """Catch-up keeps Slack's raw files dict without downloading, so local_path is missing and the engine cannot open
    the file.

    Download happens at representative selection (_pick_representatives), not
    in find_missed, so discarded candidates are not fetched; hence these tests go through sweep.
    """

    def test_the_stored_attachments_local_path_is_included(self, tmp_path: Path) -> None:
        from slack_cli_agent.slack.attachments import AttachmentStore, DownloadResult

        attachments = AttachmentStore(
            attach_dir=tmp_path / "attach",
            token_provider=lambda: "xoxb-token",
            downloader=lambda url, token: DownloadResult("image/png", b"pngdata"),
        )
        history = FakeHistoryReader(
            history={
                "C1": [{
                    "ts": "99000.0", "user": "U1", "text": "<@U_BOT> 질문",
                    "files": [{"name": "photo.png", "url_private_download": "https://slack/x", "size": 10}],
                }]
            }
        )
        service = make_service(history, attachments=attachments)

        report = service.sweep(["C1"], window=3600)

        ctx = report.missed[0]
        assert len(ctx.files) == 1
        assert ctx.files[0]["name"] == "photo.png"
        assert Path(ctx.files[0]["local_path"]).read_bytes() == b"pngdata"
        assert ctx.missed_files == 0

    def test_no_attachment_repository_leaves_source_as_is(self) -> None:
        history = FakeHistoryReader(
            history={"C1": [{"ts": "99000.0", "user": "U1", "text": "<@U_BOT> 질문"}]}
        )
        service = make_service(history)

        outcome = service.find_missed("C1", window=3600)

        assert outcome.value()[0].files == ()
