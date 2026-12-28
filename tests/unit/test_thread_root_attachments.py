"""A thread reply without files gets the photo saved from the thread's first message."""

from __future__ import annotations

import pytest
from identity_support import fake_identity
from job_queue_support import FakeJobQueue
from test_ingress import FakeWebClient, make_channels, make_ingress, mention_event

from slack_cli_agent.admin.router import AdminRouter
from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.prompt.attachment_section import AttachmentSection
from slack_cli_agent.prompt.sections import CompositionContext
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.listener import EventListener


@pytest.fixture
def admin_router() -> AdminRouter:
    return AdminRouter([])


@pytest.fixture
def listener(tmp_path) -> EventListener:
    return EventListener(FakeWebClient(), make_channels(tmp_path), ResponseGate(), identity=fake_identity())


class TestThreadRootAttachment:
    def test_thread_reply_without_files_gets_the_first_message_photo(
        self, listener, admin_router, tmp_path
    ) -> None:
        """A reply asking about the thread's photo answered that the photo could not be opened."""
        queue = FakeJobQueue()
        root = tmp_path / "attach" / "1.0"
        root.mkdir(parents=True)
        (root / "seminar.jpg").write_bytes(b"jpg")
        (root / "voice.m4a").write_bytes(b"m4a")
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
        )
        event = mention_event(text="<@U_BOT> 어떤 내용이었는지 알려줘")
        event["ts"] = "2.0"
        event["thread_ts"] = "1.0"

        ingress.handle_app_mention(event)

        ctx = queue.enqueued[0]
        assert [f["name"] for f in ctx.files] == ["seminar.jpg"]
        assert ctx.files[0]["from_thread"] is True
        assert ctx.files[0]["mimetype"] == "image/jpeg"

    def test_first_message_does_not_pick_up_its_own_folder_twice(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        root = tmp_path / "attach" / "1.0"
        root.mkdir(parents=True)
        (root / "seminar.jpg").write_bytes(b"jpg")
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
        )

        ingress.handle_app_mention(mention_event(text="<@U_BOT> 안녕"))

        assert queue.enqueued[0].files == ()

    def test_thread_photo_is_announced_apart_from_own_files(self) -> None:
        ctx = CompositionContext(
            principal=Principal(
                user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False
            ),
            files=({"name": "s.jpg", "mimetype": "image/jpeg", "local_path": "/tmp/t/s.jpg", "from_thread": True},),
        )
        text = AttachmentSection().render(ctx)
        assert "이 말에 파일이 붙어 있다." not in text
        assert "이 스레드 첫 글에 붙어 있던 파일이다." in text
        assert "- s.jpg (image/jpeg) : /tmp/t/s.jpg" in text
        assert "열어 보기 전에 앞선 답이 틀렸다고 정정하지 않는다." in text
