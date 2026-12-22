"""Mention-less posts in a channel that has no config entry."""

from __future__ import annotations

import pytest
from identity_support import fake_identity
from job_queue_support import FakeJobQueue
from test_ingress import NO_CHANNELS, FakeWebClient, make_channels, make_ingress

from slack_cli_agent.admin.router import AdminRouter
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.listener import EventListener


@pytest.fixture
def admin_router() -> AdminRouter:
    return AdminRouter([])


class TestUnaddressedInUnregisteredChannel:
    @staticmethod
    def _run(tmp_path, admin_router, event, messages=()):
        channels = make_channels(tmp_path, NO_CHANNELS)
        client = FakeWebClient()
        client._replies_response = {"messages": list(messages)}
        queue = FakeJobQueue()
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=EventListener(
                client, channels, ResponseGate(), identity=fake_identity(),
                owner_user_id="U_OWNER",
                mark_silent=lambda channel, ts: client.reactions_add(channel=channel, timestamp=ts, name="x"),
            ),
            queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            replies=replies, channels=channels,
        )
        ingress.handle_message({"type": "message", "channel": "C9", "ts": "2.0", **event})
        return queue, channels, replies, client

    JOINED = ({"user": "U_BOT", "bot_id": "B_BOT", "ts": "1.5", "text": "확인했습니다"},)

    @pytest.mark.parametrize("extra", [{}, {"thread_ts": "1.0"}])
    def test_owner_post_is_queued_without_registering(self, admin_router, tmp_path, extra) -> None:
        event = {"user": "U_OWNER", "text": "배포 상태 확인해줘", **extra}

        queue, channels, replies, _ = self._run(tmp_path, admin_router, event, self.JOINED)

        assert len(queue.enqueued) == 1
        assert channels.get("C9") is None
        assert replies == []

    @pytest.mark.parametrize("extra", [{}, {"thread_ts": "1.0"}])
    @pytest.mark.parametrize("text", ["배포 상태 확인해줘", "감사합니다"])
    def test_third_party_post_is_left_silent(self, admin_router, tmp_path, extra, text) -> None:
        event = {"user": "U1", "text": text, **extra}

        queue, channels, replies, client = self._run(tmp_path, admin_router, event, self.JOINED)

        assert queue.enqueued == []
        assert channels.get("C9") is None
        assert replies == []
        assert client.reaction_add_calls == []
