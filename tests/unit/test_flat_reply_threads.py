"""flat_reply: opt-in, and only for top-level triggers.

A thread reply is answered in its thread even on a flat channel, so a
conversation already in a thread is not cut off from its answers.
"""

from __future__ import annotations

import pytest
from pipeline_builders import build_pipeline, make_ctx, ok_response
from test_watchrunner import (
    checker,
    clocked_queue,
    fake_channel_config,
    fake_channel_list,
    fake_publish,
    response,
)

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.guard.watch import WATCH_DONE_TAG


def test_default_channel_answers_top_level_message_in_thread():
    pipeline, deps = build_pipeline(
        responses=[ok_response("답변")],
        channels={"C1": ChannelConfig(channel_id="C1", name="잡담")},
    )
    pipeline.handle(make_ctx(channel="C1"))
    assert deps["publisher"].posted[-1]["flat"] is False


def test_opted_in_channel_answers_top_level_message_flat():
    pipeline, deps = build_pipeline(
        responses=[ok_response("답변")],
        channels={"C1": ChannelConfig(channel_id="C1", name="피드", flat_reply=True)},
    )
    pipeline.handle(make_ctx(channel="C1"))
    assert deps["publisher"].posted[-1]["flat"] is True


def test_flat_channel_answers_thread_reply_in_thread():
    pipeline, deps = build_pipeline(
        responses=[ok_response("답변")],
        channels={"C1": ChannelConfig(channel_id="C1", name="피드", flat_reply=True)},
    )
    pipeline.handle(make_ctx(channel="C1", ts="1700000001.000200", thread_ts="1700000001.000100"))
    assert deps["publisher"].posted[-1]["flat"] is False


@pytest.fixture
def queue(database) -> clocked_queue:  # type: ignore[no-untyped-def]
    return clocked_queue(database)


class TestWatchReportThread:
    def test_flat_channel_watch_from_thread_reply_reports_in_thread(self, queue) -> None:
        # Registered from a reply inside the thread: its answer went to that thread, so the report does too.
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="111.2")
        publish = fake_publish()
        c = checker(
            queue=queue, run_check=lambda job, outcome: response(ok=True, body=f"끝{WATCH_DONE_TAG}"),
            publish=publish, channel_list=fake_channel_list({"C1": fake_channel_config(flat_reply=True)}),
        )
        queue.clock_time["값"] = 2000.0
        c.check_once()

        assert publish.flat_details == [False]

