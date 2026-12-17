"""A queued message the pre-send recheck already folded into a reply is not answered again.

The recheck folds a message that landed mid-turn into the reply it is about
to post, yet that message also sits in the queue as its own request. Running
it posts the same answer to the thread a second time.
"""

from __future__ import annotations

from slack_cli_agent.slack.late_addendum import ThreadConsumption
from tests.unit.test_pipeline import FakeLateAddendum, build_pipeline, make_ctx, ok_response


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
    consumption.mark("1700000001.000100", "1700000009.000000")
    pipeline, parts = build_pipeline(responses=[ok_response("다음 답")], consumption=consumption)

    pipeline.handle(make_ctx(ts="1700000010.000000", text="그다음 말"))

    assert parts["publisher"].posted[-1]["text"] == "다음 답"
