"""A queued message the pre-send recheck already folded into a reply is not answered again.

The recheck folds a message that landed mid-turn into the reply it is about
to post, yet that message also sits in the queue as its own request. Running
it posts the same answer to the thread a second time.
"""

from __future__ import annotations

import pytest
from pipeline_builders import FakeLateAddendum, FakePublisher, build_pipeline, make_ctx, ok_response

from slack_cli_agent.core.errors import PartialPostError, SlackError
from slack_cli_agent.slack.late_addendum import ThreadConsumption


def test_queued_message_already_folded_into_earlier_reply_is_not_answered_again() -> None:
    consumption = ThreadConsumption()
    checker = FakeLateAddendum("새 말", "1700000009.000000")
    pipeline, parts = build_pipeline(
        responses=[ok_response("첫 답"), ok_response("반영한 답"), ok_response("또 답")],
        late_addendum=checker, consumption=consumption,
    )
    pipeline.handle(make_ctx())
    posted_before = len(parts["publisher"].posted)
    calls_before = len(parts["runner"].calls)

    outcome = pipeline.handle(make_ctx(ts="1700000009.000000", user="U2", text="새 말"))

    assert outcome.ok and not outcome.silent
    assert len(parts["publisher"].posted) == posted_before
    assert len(parts["runner"].calls) == calls_before
    assert any(i["kind"] == "late_addendum_absorbed_skip" for i in parts["audit"].incidents)


def test_message_after_the_absorbed_one_is_still_answered() -> None:
    consumption = ThreadConsumption()
    consumption.mark(make_ctx().channel, ("1700000009.000000",))
    pipeline, parts = build_pipeline(responses=[ok_response("다음 답")], consumption=consumption)

    pipeline.handle(make_ctx(ts="1700000010.000000", text="그다음 말"))

    assert parts["publisher"].posted[-1]["text"] == "다음 답"


def test_direct_messages_folded_into_one_reply_are_not_answered_again() -> None:
    """Every DM message is its own thread, so the record cannot be kept per thread."""
    first, second, third = "1700000001.000100", "1700000008.000000", "1700000009.000000"
    checker = FakeLateAddendum("둘째 말\n\n셋째 말", second, third)
    pipeline, parts = build_pipeline(
        responses=[ok_response("첫 답"), ok_response("반영한 답"), ok_response("넷째 답")],
        late_addendum=checker, consumption=ThreadConsumption(),
    )
    pipeline.handle(make_ctx(channel="D1", ts=first, thread_ts=first))
    posted_before = len(parts["publisher"].posted)

    for ts in (second, third):
        assert pipeline.handle(make_ctx(channel="D1", ts=ts, thread_ts=ts, text="추가 말")).ok
    assert len(parts["publisher"].posted) == posted_before

    checker.addendum = ""
    fourth = "1700000008.500000"
    pipeline.handle(make_ctx(channel="D1", ts=fourth, thread_ts=fourth, text="반영되지 않은 말"))
    assert parts["publisher"].posted[-1]["text"] == "넷째 답"


class _FailingPublisher(FakePublisher):
    def __init__(self, failures: list[Exception]) -> None:
        super().__init__()
        self._failures = failures

    def post(self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False) -> str | None:
        if self._failures:
            raise self._failures.pop(0)
        return super().post(channel, thread_ts, text, rich, flat=flat)


@pytest.mark.parametrize(
    "failures",
    [[SlackError("끊김"), SlackError("또 끊김")], [PartialPostError("2/3 에서 끊김", sent=2)]],
)
def test_message_folded_into_a_reply_that_failed_to_post_is_still_answered(failures: list[Exception]) -> None:
    publisher = _FailingPublisher(failures)
    checker = FakeLateAddendum("새 말", "1700000009.000000")
    pipeline, parts = build_pipeline(
        responses=[ok_response("첫 답"), ok_response("반영한 답"), ok_response("추가 말의 답")],
        late_addendum=checker,
        consumption=ThreadConsumption(), publisher=publisher,
    )
    assert pipeline.handle(make_ctx()).post_failed
    calls_before = len(parts["runner"].calls)
    checker.addendum = ""  # nothing is newer than the follow-up itself

    outcome = pipeline.handle(make_ctx(ts="1700000009.000000", user="U2", text="새 말"))

    assert outcome.ok and not outcome.post_failed
    assert len(parts["runner"].calls) == calls_before + 1
    assert publisher.posted[-1]["text"] == "추가 말의 답"
