from __future__ import annotations

import pytest

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.policy import (
    ResponsePolicy,
    ThreadState,
    addresses_someone_else,
)

asuka = "<@U0EXAMPLE03>"


@pytest.fixture
def policy() -> ResponsePolicy:
    return ResponsePolicy(ResponseGate())


def channel(**overrides: object) -> ChannelConfig:
    return ChannelConfig.from_dict("C1", dict(overrides))


class TestConsiders:
    def test_an_unregistered_channel_takes_the_default(self, policy: ResponsePolicy) -> None:
        assert policy.considers(None) is True

    def test_null_counts_as_unset(self, policy: ResponsePolicy) -> None:
        assert policy.considers(channel(answer_unaddressed=None)) is True
        assert policy.answers_top_level(channel(answer_top_level=None)) is True

    def test_answer_unaddressed_off_means_not_target(
        self, policy: ResponsePolicy
    ) -> None:
        assert policy.considers(channel(answer_unaddressed=False)) is False

    def test_when_on_it_is_a_target(self, policy: ResponsePolicy) -> None:
        assert policy.considers(channel(answer_unaddressed=True)) is True

    def test_a_missing_value_counts_as_enabled(self, policy: ResponsePolicy) -> None:
        assert policy.considers(channel()) is True


class TestAnswersTopLevel:
    def test_an_unregistered_channel_takes_the_default_for_top_level_posts(self, policy: ResponsePolicy) -> None:
        assert policy.answers_top_level(None) is True

    def test_answer_top_level_off_means_not_target(self, policy: ResponsePolicy) -> None:
        assert policy.answers_top_level(channel(answer_top_level=False)) is False

    def test_default_channel_answers_top_post(self, policy: ResponsePolicy) -> None:
        assert policy.answers_top_level(channel()) is True

    def test_answer_unaddressed_alone_does_not_open_top_post(self, policy: ResponsePolicy) -> None:
        assert policy.answers_top_level(channel(answer_unaddressed=True, answer_top_level=False)) is False

    def test_answer_top_level_on_means_target(self, policy: ResponsePolicy) -> None:
        assert policy.answers_top_level(channel(answer_top_level=True)) is True


class TestAnswers:
    def test_does_not_accept_thread_without_bot(self, policy: ResponsePolicy) -> None:
        state = ThreadState(joined=False, bot_asked=False)
        assert policy.answers(channel(answer_unaddressed=True), "이거 해줘", state) is False

    def test_accepts_business_in_bot_thread(self, policy: ResponsePolicy) -> None:
        state = ThreadState(joined=True, bot_asked=False)
        assert policy.answers(channel(answer_unaddressed=True), "이거 해줘", state) is True

    def test_speech_of_only_interjections_is_not_received(self, policy: ResponsePolicy) -> None:
        state = ThreadState(joined=True, bot_asked=False)
        assert policy.answers(channel(answer_unaddressed=True), "감사합니다", state) is False

    def test_accepts_short_reply_after_bot_asked_back(self, policy: ResponsePolicy) -> None:
        state = ThreadState(joined=True, bot_asked=True)
        assert policy.answers(channel(answer_unaddressed=True), "ㅇㅇ", state) is True

    def test_a_disabled_channel_is_not_received_even_in_a_thread_the_bot_joined(
        self, policy: ResponsePolicy
    ) -> None:
        state = ThreadState(joined=True, bot_asked=True)
        assert policy.answers(channel(answer_unaddressed=False), "이거 해줘", state) is False


class TestAddressedToOther:
    """A message addressed to another participant belongs to that participant.

    With several bots in one thread, "not addressed to me" differs from "addressed to nobody".
    """

    @pytest.mark.parametrize(
        "text",
        [
            f"{asuka} 리뷰해주세요",
            f"{asuka}\n리뷰해주세요",
            f"  {asuka}, 이거 해줘",
            "<@U0EXAMPLE03|아스카> 이거 해줘",
            f"{asuka} <@U0EXAMPLE04> 둘이 정리해주세요",
        ],
    )
    def test_leading_mention_belongs_to_someone_else(self, text: str) -> None:
        assert addresses_someone_else(text) is True

    @pytest.mark.parametrize(
        "text",
        [
            "이거 해줘",
            f"아까 {asuka} 가 말한 것 확인해줘",
            "<!here> 다들 확인해주세요",
            "",
        ],
    )
    def test_not_a_designated_recipient_means_no(self, text: str) -> None:
        assert addresses_someone_else(text) is False

    def test_does_not_accept_if_calling_other_bot_even_in_bot_thread(
        self, policy: ResponsePolicy
    ) -> None:
        state = ThreadState(joined=True, bot_asked=False)
        conf = channel(answer_unaddressed=True)
        assert policy.answers(conf, f"{asuka} 리뷰해주세요", state) is False

    def test_does_not_accept_calling_another_bot_even_right_after_a_clarifying_question(
        self, policy: ResponsePolicy
    ) -> None:
        state = ThreadState(joined=True, bot_asked=True)
        for level in ("quiet", "normal", "active"):
            conf = channel(answer_unaddressed=True, chat=level)
            assert policy.answers(conf, f"{asuka} 네 진행해", state) is False

    def test_a_mention_that_came_as_a_reference_is_accepted_as_is(self, policy: ResponsePolicy) -> None:
        state = ThreadState(joined=True, bot_asked=False)
        conf = channel(answer_unaddressed=True)
        assert policy.answers(conf, f"아까 {asuka} 가 말한 것 확인해줘", state) is True


class TestChatLevel:
    def test_quiet_accepts_only_answers_to_a_question_asked_back(self, policy: ResponsePolicy) -> None:
        conf = channel(answer_unaddressed=True, chat="quiet")
        errand = ThreadState(joined=True, bot_asked=False)
        clarifying_answer = ThreadState(joined=True, bot_asked=True)
        assert policy.answers(conf, "이거 해줘", errand) is False
        assert policy.answers(conf, "ㅇㅇ", clarifying_answer) is True

    def test_active_accepts_thread_without_bot_too(self, policy: ResponsePolicy) -> None:
        conf = channel(answer_unaddressed=True, chat="active")
        state = ThreadState(joined=False, bot_asked=False)
        assert policy.answers(conf, "이거 해줘", state) is True

    def test_active_still_rejects_interjection_only_remark(self, policy: ResponsePolicy) -> None:
        conf = channel(answer_unaddressed=True, chat="active")
        state = ThreadState(joined=False, bot_asked=False)
        assert policy.answers(conf, "감사합니다", state) is False

    def test_a_channel_without_a_set_verbosity_is_the_same_as_normal(self, policy: ResponsePolicy) -> None:
        state = ThreadState(joined=False, bot_asked=False)
        assert policy.answers(channel(answer_unaddressed=True), "이거 해줘", state) is False
        assert (
            policy.answers(channel(answer_unaddressed=True, chat="normal"), "이거 해줘", state)
            is False
        )


class TestReplyRatio:
    def test_missing_ratio_answers_everything(self) -> None:
        policy = ResponsePolicy(ResponseGate(), draw=lambda: 0.99)
        assert policy.sampled(channel(), exempt=False) is True
        assert policy.sampled(None, exempt=False) is True

    def test_half_ratio_drops_draws_at_or_above_it(self) -> None:
        cfg = channel(reply_ratio=0.5)
        assert ResponsePolicy(ResponseGate(), draw=lambda: 0.49).sampled(cfg, exempt=False) is True
        assert ResponsePolicy(ResponseGate(), draw=lambda: 0.5).sampled(cfg, exempt=False) is False

    def test_exempt_message_is_never_dropped(self) -> None:
        policy = ResponsePolicy(ResponseGate(), draw=lambda: 0.99)
        assert policy.sampled(channel(reply_ratio=0), exempt=True) is True

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [(None, 1.0), ("x", 1.0), (True, 1.0), (2, 1.0), (-1, 0.0), ("0.5", 0.5), (float("nan"), 1.0)],
    )
    def test_ratio_is_parsed_and_clamped(self, raw: object, expected: float) -> None:
        assert channel(reply_ratio=raw).reply_ratio == expected
