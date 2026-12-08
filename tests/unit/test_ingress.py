"""IngressService: from Slack event intake to job queue enqueue; it never calls the engine."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from identity_support import fake_identity

from slack_cli_agent.admin.admission import AdminAdmission
from slack_cli_agent.admin.command import AdminCommand, AdminContext, AdminResult
from slack_cli_agent.admin.router import AdminRouter
from slack_cli_agent.auth.policy import AccessPolicy
from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.access import RequestAccess
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.ingress import IngressService
from slack_cli_agent.core.spawn import InlineTaskSpawner, TaskSpawner
from slack_cli_agent.core.unregistered import UnregisteredNoticeLog
from slack_cli_agent.jobs.ports import Job, JobQueue, ReclaimResult
from slack_cli_agent.observability.notices import NoticeCatalog, NoticeKey
from slack_cli_agent.reliability.dedup import DeduplicationTracker
from slack_cli_agent.slack.attachments import AttachmentStore, DownloadResult, SavedAttachment
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.gateway import SlackGateway
from slack_cli_agent.slack.listener import EventListener
from slack_cli_agent.slack.mentions import SelfMentionStripper
from slack_cli_agent.slack.reactions import ReactionMarker


class FakeWebClient:
    """Fakes only the reaction and thread-reply calls."""

    def __init__(self) -> None:
        self.reaction_add_calls: list[tuple[str, str, str]] = []
        self.reaction_remove_calls: list[tuple[str, str, str]] = []
        self._replies_response: dict = {"messages": []}

    def reactions_add(self, *, channel, timestamp, name):
        self.reaction_add_calls.append((channel, timestamp, name))

    def reactions_remove(self, *, channel, timestamp, name):
        self.reaction_remove_calls.append((channel, timestamp, name))

    def conversations_replies(self, **kwargs):
        return self._replies_response


class FakeJobQueue:
    """Of the JobQueue contract, only enqueue matters here."""

    def __init__(
        self,
        *,
        enqueue_result: bool = True,
        raise_on_enqueue: bool = False,
        fail_times: int = 0,
        blocked: bool = False,
    ) -> None:
        self.enqueued: list[RequestContext] = []
        self._enqueue_result = enqueue_result
        self._raise_on_enqueue = raise_on_enqueue
        self._fail_times = fail_times
        self._blocked = blocked
        # Without this cap passed through, a request that failed for good never gets retried.
        self.enqueue_limits: list[int] = []

    def enqueue(self, ctx: RequestContext, max_attempts: int = 0) -> bool:
        if self._fail_times > 0:
            self._fail_times -= 1
            raise RuntimeError("큐 저장소 장애")
        if self._raise_on_enqueue:
            raise RuntimeError("큐 저장소 장애")
        self.enqueued.append(ctx)
        self.enqueue_limits.append(max_attempts)
        return self._enqueue_result

    def claim_next(self, worker_id: str) -> Job | None:
        raise NotImplementedError

    def claim_next_representative(
        self, worker_id: str
    ) -> tuple[Job | None, list[RequestContext]]:
        raise NotImplementedError

    def heartbeat(self, job_id: int, lease: str) -> None:
        raise NotImplementedError

    def complete(self, job_id: int, ok: bool, failure: str = "", *, lease: str) -> bool:
        raise NotImplementedError

    def requeue(self, job_id: int, *, lease: str) -> bool:
        raise NotImplementedError

    def reclaim_stale(
        self, deadline: float, max_attempts: int, exclude_ids: Collection[int] = ()
    ) -> ReclaimResult:
        raise NotImplementedError

    def blocked_on_thread(self, thread_ts: str, message_ts: str) -> bool:
        return self._blocked

    def pending(self, limit: int = 50) -> list[Job]:
        raise NotImplementedError

    def counts(self) -> dict[str, int]:
        raise NotImplementedError

    def purge_finished(self, before: float) -> int:
        raise NotImplementedError


class RecordingAdminCommand(AdminCommand):
    """Admin command stand-in that matches "!ping"."""

    name = "ping"
    required_trust = TrustLevel.GENERAL

    def matches(self, text: str) -> bool:
        return text.strip() == "!ping"

    def execute(self, ctx: AdminContext) -> AdminResult:
        return AdminResult(message="pong")


def make_profile(tmp_path: Path) -> Profile:
    return Profile.from_dict(
        {
            "name": "example",
            "display_name": "예시봇",
            "primary_engine": {"type": "claude", "binary": "claude", "model": "m"},
            "owner_user_id": "U_OWNER",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
        }
    )


@pytest.fixture
def gate() -> ResponseGate:
    return ResponseGate()


@pytest.fixture
def registry() -> ChannelRegistry:
    return ChannelRegistry(Path("/nonexistent.json"))


@pytest.fixture
def listener(registry: ChannelRegistry, gate: ResponseGate) -> EventListener:
    return EventListener(FakeWebClient(), registry, gate, identity=fake_identity())


@pytest.fixture
def admin_router() -> AdminRouter:
    return AdminRouter([RecordingAdminCommand()])


NO_CHANNELS: Mapping[str, Any] = {}


def make_channels(tmp_path: Path, registered: Mapping[str, Any] | None = None) -> ChannelRegistry:
    """Writes a real channels file; auto-registration writes to it, which a read-only fake would hide."""
    path = tmp_path / "channels.json"
    entries = {"C1": {"name": "테스트"}} if registered is None else registered
    path.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    return ChannelRegistry(path)


def make_ingress(
    *,
    listener: EventListener,
    queue: JobQueue,
    dedup: DeduplicationTracker | None = None,
    reactions: ReactionMarker | None = None,
    attachments: AttachmentStore | None = None,
    admin_router: AdminRouter,
    tmp_path: Path,
    replies: list[tuple[str, str, str]] | None = None,
    reactions_seen: list[tuple[str, str, str, str]] | None = None,
    job_max_attempts: int = 0,
    enqueue_attempts: int = 1,
    spawn: TaskSpawner | None = None,
    assistant: Any = None,
    lock_budget: Any = None,
    channels: ChannelRegistry | None = None,
    is_shutting_down: Callable[[], bool] | None = None,
    dm_reply: Callable[[str, str, str], None] | None = None,
    dm_attempt: Callable[[str, str, str], None] | None = None,
) -> IngressService:
    profile = make_profile(tmp_path)
    channels = channels if channels is not None else make_channels(tmp_path)
    reply_log = replies if replies is not None else []
    reaction_log = reactions_seen if reactions_seen is not None else []

    def admin_context_builder(ctx: RequestContext) -> AdminContext:
        principal = Principal(
            user_id=ctx.user, channel=ctx.channel, trust=TrustLevel.GENERAL,
            is_direct_message=ctx.is_direct_message,
        )
        return AdminContext(
            principal=principal, channel=ctx.channel, thread_ts=ctx.thread_ts,
            channels=channels, profile=profile,
        )

    def reply(channel: str, thread_ts: str, text: str) -> None:
        reply_log.append((channel, thread_ts, text))

    def on_reaction(emoji: str, channel: str, ts: str, by_user: str) -> None:
        reaction_log.append((emoji, channel, ts, by_user))

    return IngressService(
        listener=listener,
        access=RequestAccess(
            policy=AccessPolicy(profile, channels),
            channels=channels,
            channel_name=lambda channel: f"이름-{channel}",
            notices=NoticeCatalog(),
            reply=reply,
            owner_user_id="U_OWNER",
            bot_name="예시봇",
            self_user_id=lambda: "U_BOT",
            notice_log=UnregisteredNoticeLog(tmp_path / "unregistered.json"),
        ),
        strip_self_mention=SelfMentionStripper(fake_identity()).remove_self,
        dedup=dedup if dedup is not None else DeduplicationTracker(),
        queue=queue,
        reactions=reactions if reactions is not None else ReactionMarker(FakeWebClient()),
        attachments=attachments
        if attachments is not None
        else AttachmentStore(
            attach_dir=tmp_path / "attach",
            token_provider=lambda: "",
            downloader=lambda url, token: DownloadResult("image/png", b""),
        ),
        admin=AdminAdmission(
            router=admin_router,
            context_builder=admin_context_builder,
            reply=reply,
        ),
        reply=reply,
        allowed_reactions=frozenset({"dango"}),
        on_reaction=on_reaction,
        spawn=spawn if spawn is not None else InlineTaskSpawner(),
        assistant=assistant,
        job_max_attempts=job_max_attempts,
        enqueue_attempts=enqueue_attempts,
        sleep=lambda _seconds: None,
        lock_budget=lock_budget,
        notices=NoticeCatalog(),
        is_shutting_down=is_shutting_down,
        dm_reply=dm_reply,
        dm_attempt=dm_attempt,
    )


def mention_event(
    ts: str = "1.0",
    text: str = "<@U_BOT> 안녕",
    files: list[dict] | None = None,
    user: str = "U1",
    channel: str = "C1",
) -> dict:
    event: dict[str, Any] = {"channel": channel, "user": user, "ts": ts, "text": text}
    if files is not None:
        event["files"] = files
    return event


def dm_event(ts: str = "1.0", text: str = "안녕", user: str = "U1", channel: str = "D1") -> dict:
    return {
        "channel": channel, "channel_type": "im", "user": user, "ts": ts, "text": text,
    }




class TestQueueing:
    def test_a_mention_event_enters_the_queue(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path)

        ingress.handle_app_mention(mention_event())

        assert len(queue.enqueued) == 1
        assert queue.enqueued[0].channel == "C1"
        assert queue.enqueued[0].ts == "1.0"

    def test_same_event_arriving_twice_enters_queue_once(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path)

        ingress.handle_app_mention(mention_event())
        ingress.handle_app_mention(mention_event())

        assert len(queue.enqueued) == 1

    def test_event_for_which_event_listener_returned_none_not_queued(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path)

        # A channel message with no mention and no thread parent makes from_message return None.
        ingress.handle_message({"channel": "C1", "user": "U1", "ts": "1.0", "text": "그냥 잡담"})

        assert queue.enqueued == []


class TestReactionMark:
    def test_newly_entering_queue_gets_intake_marker(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        client = FakeWebClient()
        reactions = ReactionMarker(client)
        ingress = make_ingress(
            listener=listener, queue=queue, reactions=reactions,
            admin_router=admin_router, tmp_path=tmp_path,
        )

        ingress.handle_app_mention(mention_event())

        assert client.reaction_add_calls == [("C1", "1.0", "eyes")]

    def test_no_preceding_request_sets_no_standby_marker(self, listener, admin_router, tmp_path) -> None:
        """An unconditional hourglass would always ride along with eyes and stop meaning "waiting"."""
        queue = FakeJobQueue(blocked=False)
        client = FakeWebClient()
        reactions = ReactionMarker(client)
        ingress = make_ingress(
            listener=listener, queue=queue, reactions=reactions,
            admin_router=admin_router, tmp_path=tmp_path,
        )

        ingress.handle_app_mention(mention_event())

        assert ("C1", "1.0", "hourglass") not in client.reaction_add_calls

    def test_earlier_request_in_same_thread_attaches_standby_marker(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue(blocked=True)
        client = FakeWebClient()
        reactions = ReactionMarker(client)
        ingress = make_ingress(
            listener=listener, queue=queue, reactions=reactions,
            admin_router=admin_router, tmp_path=tmp_path,
        )

        ingress.handle_app_mention(mention_event())

        assert client.reaction_add_calls == [("C1", "1.0", "hourglass")]

    def test_no_reaction_when_enqueue_returns_false(
        self, listener, admin_router, tmp_path
    ) -> None:
        """Without this branch the same request gets the waiting mark twice."""
        queue = FakeJobQueue(enqueue_result=False)
        client = FakeWebClient()
        reactions = ReactionMarker(client)
        ingress = make_ingress(
            listener=listener, queue=queue, reactions=reactions,
            admin_router=admin_router, tmp_path=tmp_path,
        )

        ingress.handle_app_mention(mention_event())

        assert queue.enqueued
        assert client.reaction_add_calls == []


class TestAccessVerdict:
    def test_owner_passes_even_in_unregistered_channel(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            channels=make_channels(tmp_path, NO_CHANNELS),
        )

        ingress.handle_app_mention(mention_event(channel="C9", user="U_OWNER"))

        assert len(queue.enqueued) == 1

    def test_a_third_party_mention_in_an_unregistered_channel_is_not_taken_in_and_calls_the_owner(
        self, listener, admin_router, tmp_path
    ) -> None:
        """Without the notice the caller only gets silence and assumes the bot is broken."""
        queue = FakeJobQueue()
        replies: list[tuple[str, str, str]] = []
        client = FakeWebClient()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            replies=replies, reactions=ReactionMarker(client),
            channels=make_channels(tmp_path, NO_CHANNELS),
        )

        ingress.handle_app_mention(mention_event(channel="C9", user="U1", ts="5.0"))

        assert queue.enqueued == []
        assert client.reaction_add_calls == []
        assert len(replies) == 1
        channel, thread_ts, body = replies[0]
        assert (channel, thread_ts) == ("C9", "5.0")
        assert "<@U_OWNER>" in body and "<@U1>님" in body

    def test_a_bot_mention_in_an_unregistered_channel_does_not_call_the_owner(
        self, listener, admin_router, tmp_path
    ) -> None:
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, replies=replies,
            channels=make_channels(tmp_path, NO_CHANNELS),
        )
        event = mention_event(channel="C9", user="U_PEER")
        event["bot_id"] = "B_PEER"

        ingress.handle_app_mention(event)

        assert replies == []

    def test_calls_owner_when_bot_itself_invited_to_unregistered_channel(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            replies=replies, channels=make_channels(tmp_path, NO_CHANNELS),
        )

        ingress.handle_message({
            "type": "message", "subtype": "channel_join", "channel": "C9",
            "user": "U_BOT", "inviter": "U9", "ts": "6.0", "text": "<@U_BOT> 님이 채널에 참여함",
        })

        assert queue.enqueued == []
        assert len(replies) == 1
        channel, thread_ts, body = replies[0]
        assert (channel, thread_ts) == ("C9", "")
        assert "<@U_OWNER>" in body and "<@U9>님이" in body

    def test_does_not_call_when_owner_invites_bot(self, listener, admin_router, tmp_path) -> None:
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, replies=replies, channels=make_channels(tmp_path, NO_CHANNELS),
        )

        ingress.handle_message({
            "type": "message", "subtype": "channel_join", "channel": "C9",
            "user": "U_BOT", "inviter": "U_OWNER", "ts": "6.0",
        })

        assert replies == []

    def test_a_third_party_in_a_registered_channel_passes(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            channels=make_channels(tmp_path, {"C1": {"name": "테스트"}}),
        )

        ingress.handle_app_mention(mention_event(channel="C1", user="U1"))

        assert len(queue.enqueued) == 1

    def test_dm_from_non_owner_is_ignored(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            replies=replies,
        )

        ingress.handle_message(dm_event(user="U1"))

        assert queue.enqueued == []
        assert replies == []

    def test_even_a_registered_dm_is_ignored_if_not_the_owner(
        self, listener, admin_router, tmp_path
    ) -> None:
        """DMs are filtered before registration is checked; the channels file may hold D-prefixed entries."""
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            channels=make_channels(tmp_path, {"D1": {"name": "쪽지"}}),
        )

        ingress.handle_message(dm_event(user="U1", channel="D1"))

        assert queue.enqueued == []

    def test_owner_dm_passes_through(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
        )

        ingress.handle_message(dm_event(user="U_OWNER"))

        assert len(queue.enqueued) == 1

    def test_a_third_party_in_an_unregistered_channel_cannot_use_admin_commands_either(
        self, listener, admin_router, tmp_path
    ) -> None:
        """The access check runs before admin command handling; the other order lets commands slip through."""
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, replies=replies,
            channels=make_channels(tmp_path, NO_CHANNELS),
        )

        ingress.handle_app_mention(mention_event(channel="C9", user="U1", text="!ping"))

        assert all("pong" not in body for _, _, body in replies)


class TestChannelRegisteredByOwnerCall:
    """With the access check alone and this missing, unregistered channels go completely silent."""

    def test_registers_when_owner_calls_and_guidance_goes_out_only_then(
        self, listener, admin_router, tmp_path
    ) -> None:
        channels = make_channels(tmp_path, NO_CHANNELS)
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, replies=replies, channels=channels,
        )

        ingress.handle_app_mention(mention_event(channel="C9", user="U_OWNER"))

        registration = channels.get("C9")
        assert registration is not None
        assert registration.name == "이름-C9"
        assert replies == [("C9", "1.0", NoticeCatalog().render(NoticeKey.JOINED))]

    def test_no_guidance_in_already_registered_channel(
        self, listener, admin_router, tmp_path
    ) -> None:
        channels = make_channels(tmp_path, {"C1": {"name": "테스트"}})
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, replies=replies, channels=channels,
        )

        ingress.handle_app_mention(mention_event(channel="C1", user="U_OWNER"))

        assert replies == []
        remainder = channels.get("C1")
        assert remainder is not None and remainder.name == "테스트", "기존 설정을 덮어쓰면 안 된다"

    def test_owner_dm_is_not_registered(self, listener, admin_router, tmp_path) -> None:
        channels = make_channels(tmp_path, NO_CHANNELS)
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, replies=replies, channels=channels,
        )

        ingress.handle_message(dm_event(user="U_OWNER"))

        assert channels.channel_ids() == []
        assert replies == []

    def test_admin_command_does_not_register_channel(self, listener, admin_router, tmp_path) -> None:
        """Admin command handling runs before registration, so a command alone never registers a channel."""
        channels = make_channels(tmp_path, NO_CHANNELS)
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, channels=channels,
        )

        ingress.handle_app_mention(mention_event(channel="C9", user="U_OWNER", text="!ping"))

        assert channels.channel_ids() == []


class TestAdminCommand:
    def test_admin_command_skips_queue_and_replies_on_the_spot(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router,
            tmp_path=tmp_path, replies=replies,
        )

        ingress.handle_app_mention(mention_event(text="!ping"))

        assert queue.enqueued == []
        assert replies == [("C1", "1.0", "pong")]


class TestReactionEvent:
    def test_a_reaction_event_goes_to_the_callback_not_the_queue(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        reaction_seen: list[tuple[str, str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router,
            tmp_path=tmp_path, reactions_seen=reaction_seen,
        )
        event = {
            "reaction": "dango",
            "item": {"type": "message", "channel": "C1", "ts": "1.0"},
            "item_user": "U_BOT",
            "user": "U1",
        }

        ingress.handle_reaction(event)

        assert queue.enqueued == []
        assert reaction_seen == [("dango", "C1", "1.0", "U1")]

    def test_the_review_runs_outside_the_event_handler(
        self, listener, admin_router, tmp_path
    ) -> None:
        """A review calls the engine and takes minutes; running it inline blocks every socket event."""
        spawned: list[tuple[str, Callable[[], None]]] = []

        class RecordingSpawner(TaskSpawner):
            def spawn(self, name, work):
                spawned.append((name, work))

        reaction_seen: list[tuple[str, str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, reactions_seen=reaction_seen, spawn=RecordingSpawner(),
        )
        event = {
            "reaction": "dango",
            "item": {"type": "message", "channel": "C1", "ts": "1.0"},
            "item_user": "U_BOT",
            "user": "U1",
        }

        ingress.handle_reaction(event)

        assert reaction_seen == []
        assert [name for name, _ in spawned] == ["점검:dango"]
        spawned[0][1]()
        assert reaction_seen == [("dango", "C1", "1.0", "U1")]

    def test_a_reaction_in_an_unregistered_channel_also_reaches_the_callback(
        self, listener, admin_router, tmp_path
    ) -> None:
        """Intake does not filter reactions; `Application.on_reaction` decides who may run a review."""
        reaction_seen: list[tuple[str, str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, reactions_seen=reaction_seen,
            channels=make_channels(tmp_path, NO_CHANNELS),
        )
        event = {
            "reaction": "dango",
            "item": {"type": "message", "channel": "C9", "ts": "1.0"},
            "item_user": "U_BOT",
            "user": "U1",
        }

        ingress.handle_reaction(event)

        assert reaction_seen == [("dango", "C9", "1.0", "U1")]

    def test_the_callback_does_not_get_invoked_for_a_non_target_emoji(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        reaction_seen: list[tuple[str, str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router,
            tmp_path=tmp_path, reactions_seen=reaction_seen,
        )
        event = {
            "reaction": "thumbsup",
            "item": {"type": "message", "channel": "C1", "ts": "1.0"},
            "item_user": "U_BOT",
            "user": "U1",
        }

        ingress.handle_reaction(event)

        assert reaction_seen == []


class TestRegister:
    def test_after_register_dispatch_the_actual_distribution_path_works(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path)
        gateway = SlackGateway(client=FakeWebClient())

        ingress.register(gateway)
        gateway.dispatch("app_mention", mention_event())

        assert len(queue.enqueued) == 1


class TestAgentPanel:
    """The agent panel sends this event when a thread opens; subscribing without dispatch opens an empty panel."""

    def test_after_register_agent_thread_start_goes_to_the_panel(
        self, listener, admin_router, tmp_path
    ) -> None:
        seen_item: list[dict] = []

        class FakePanel:
            def thread_started(self, event):
                seen_item.append(dict(event))

        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, assistant=FakePanel(),
        )
        gateway = SlackGateway(client=FakeWebClient())
        ingress.register(gateway)

        opened_state = {"assistant_thread": {"channel_id": "D1", "user_id": "U_OWNER"}}
        gateway.dispatch("assistant_thread_started", opened_state)

        assert seen_item == [opened_state]

    def test_no_greeting_in_panel_of_non_owner_human(
        self, listener, admin_router, tmp_path
    ) -> None:
        """The panel is a DM: greeting a non-owner advertises the bot while every later message is ignored."""
        seen_item: list[dict] = []

        class FakePanel:
            def thread_started(self, event):
                seen_item.append(dict(event))

        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, assistant=FakePanel(),
        )

        ingress.handle_assistant_thread_started(
            {"assistant_thread": {"channel_id": "D1", "user_id": "U1"}}
        )

        assert seen_item == []

    def test_no_panel_means_nothing_happens(self, listener, admin_router, tmp_path) -> None:
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router, tmp_path=tmp_path,
        )
        gateway = SlackGateway(client=FakeWebClient())
        ingress.register(gateway)
        gateway.dispatch(
            "assistant_thread_started",
            {"assistant_thread": {"channel_id": "D1", "user_id": "U_OWNER"}},
        )


class TestResilience:
    def test_event_receive_loop_survives_queue_registration_exception(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue(raise_on_enqueue=True)
        ingress = make_ingress(listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path)
        gateway = SlackGateway(client=FakeWebClient())
        ingress.register(gateway)

        # If the exception escaped, this call itself would fail.
        gateway.dispatch("app_mention", mention_event(ts="1.0"))

        queue2 = FakeJobQueue()
        ingress2 = make_ingress(listener=listener, queue=queue2, admin_router=admin_router, tmp_path=tmp_path)
        ingress2.handle_app_mention(mention_event(ts="2.0"))
        assert len(queue2.enqueued) == 1


class TestRequestWhoseLoadingFailed:
    """Slack acks first: a failed enqueue revives only via redelivery, which a dedup mark would block."""

    def test_a_loading_failure_makes_the_same_event_be_received_and_handled_again(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue(fail_times=1)
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path
        )

        ingress.handle_app_mention(mention_event(ts="1.0"))
        assert queue.enqueued == []

        ingress.handle_app_mention(mention_event(ts="1.0"))
        assert len(queue.enqueued) == 1

    def test_a_single_loading_failure_is_retried_on_the_spot(
        self, listener, admin_router, tmp_path
    ) -> None:
        """Slack does not resend an acked event, so this is the only chance to retry."""
        queue = FakeJobQueue(fail_times=1)
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            enqueue_attempts=3,
        )

        ingress.handle_app_mention(mention_event(ts="1.0"))

        assert len(queue.enqueued) == 1

    def test_notifies_the_thread_if_it_fails_to_the_end(
        self, listener, admin_router, tmp_path
    ) -> None:
        """A silent drop leaves the asker waiting for an answer that never comes."""
        replies: list[tuple[str, str, str]] = []
        queue = FakeJobQueue(raise_on_enqueue=True)
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            replies=replies, enqueue_attempts=2,
        )

        ingress.handle_app_mention(mention_event(ts="1.0"))

        assert replies, "접수 실패를 알리지 않았다"
        assert "접수" in replies[-1][2]

    def test_admin_command_is_not_reverted(
        self, listener, admin_router, tmp_path
    ) -> None:
        """An admin command takes effect inline, so letting it be redelivered would run it twice."""
        replies: list[tuple[str, str, str]] = []
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            replies=replies,
        )

        ingress.handle_app_mention(mention_event(ts="1.0", text="!ping"))
        ingress.handle_app_mention(mention_event(ts="1.0", text="!ping"))

        assert [r[2] for r in replies] == ["pong"]
        assert queue.enqueued == []

    def test_attachment_save_failing_is_still_treated_as_intake_failure(
        self, listener, admin_router, tmp_path
    ) -> None:
        """Attachment saving runs before enqueue, so a failure there dropped the request with no mark or notice."""
        replies: list[tuple[str, str, str]] = []

        class raising_attachment(AttachmentStore):
            def __init__(self) -> None:
                super().__init__(
                    attach_dir=tmp_path / "attach",
                    token_provider=lambda: "",
                    downloader=lambda url, token: DownloadResult("image/png", b""),
                )

            def save(self, event: Mapping[str, Any]) -> list[SavedAttachment]:
                raise OSError("디스크 없음")

        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            attachments=raising_attachment(), replies=replies,
        )

        ingress.handle_app_mention(mention_event(ts="1.0", files=[{"url_private": "u", "name": "a.png"}]))

        assert replies, "첨부 저장 실패를 알리지 않았다"

    def test_a_successful_re_intake_clears_the_failure_marker(
        self, listener, admin_router, tmp_path
    ) -> None:
        client = FakeWebClient()
        queue = FakeJobQueue(fail_times=1)
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            reactions=ReactionMarker(client), enqueue_attempts=1,
        )

        ingress.handle_app_mention(mention_event(ts="1.0"))
        assert ("C1", "1.0", "x") in client.reaction_add_calls

        client.reaction_remove_calls.clear()
        ingress.handle_app_mention(mention_event(ts="1.0"))

        assert ("C1", "1.0", "x") in client.reaction_remove_calls

    def test_does_not_go_remove_marker_if_never_failed(
        self, listener, admin_router, tmp_path
    ) -> None:
        """A healthy request must not spend an extra Slack call."""
        client = FakeWebClient()
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, reactions=ReactionMarker(client),
        )

        ingress.handle_app_mention(mention_event(ts="1.0"))

        assert all(name != "x" for _c, _t, name in client.reaction_remove_calls)

    def test_a_successful_load_keeps_blocking_redelivery(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path
        )

        ingress.handle_app_mention(mention_event(ts="1.0"))
        ingress.handle_app_mention(mention_event(ts="1.0"))

        assert len(queue.enqueued) == 1

    def test_prevents_redelivery_even_if_false_returned_because_already_in_queue(
        self, listener, admin_router, tmp_path
    ) -> None:
        """False means already queued rather than failed, so there is nothing to revive."""
        queue = FakeJobQueue(enqueue_result=False)
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path
        )

        ingress.handle_app_mention(mention_event(ts="1.0"))
        ingress.handle_app_mention(mention_event(ts="1.0"))

        assert len(queue.enqueued) == 1


class TestAttachments:
    def test_attachment_present_saves_and_reflects_path_in_context(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()

        def downloader(url: str, token: str) -> DownloadResult:
            return DownloadResult(content_type="image/png", data=b"pngdata")

        attachments = AttachmentStore(
            attach_dir=tmp_path / "attach",
            token_provider=lambda: "xoxb-token",
            downloader=downloader,
        )
        ingress = make_ingress(
            listener=listener, queue=queue, attachments=attachments,
            admin_router=admin_router, tmp_path=tmp_path,
        )
        event = mention_event()
        event["files"] = [
            {"name": "photo.png", "url_private_download": "https://slack/x", "size": 10}
        ]

        ingress.handle_app_mention(event)

        assert len(queue.enqueued) == 1
        ctx = queue.enqueued[0]
        assert len(ctx.files) == 1
        assert ctx.files[0]["name"] == "photo.png"
        assert "local_path" in ctx.files[0]
        assert Path(ctx.files[0]["local_path"]).read_bytes() == b"pngdata"
        assert ctx.missed_files == 0

    def test_partial_download_failure_stays_as_missed_files(
        self, listener, admin_router, tmp_path
    ) -> None:
        """Unsaved files must still reach the context so the prompt can mention that they exist."""
        queue = FakeJobQueue()

        def downloader(url: str, token: str) -> DownloadResult:
            if "ok" in url:
                return DownloadResult(content_type="image/png", data=b"pngdata")
            return DownloadResult(content_type="text/html", data=b"<html>login</html>")

        attachments = AttachmentStore(
            attach_dir=tmp_path / "attach",
            token_provider=lambda: "xoxb-token",
            downloader=downloader,
        )
        ingress = make_ingress(
            listener=listener, queue=queue, attachments=attachments,
            admin_router=admin_router, tmp_path=tmp_path,
        )
        event = mention_event()
        event["files"] = [
            {"name": "ok.png", "url_private_download": "https://slack/ok", "size": 10},
            {"name": "bad.png", "url_private_download": "https://slack/bad", "size": 10},
        ]

        ingress.handle_app_mention(event)

        ctx = queue.enqueued[0]
        assert len(ctx.files) == 1
        assert ctx.missed_files == 1


class TestAdminCommandWithMention:
    def test_admin_command_given_by_calling_name_also_works(
        self, listener, admin_router, tmp_path
    ) -> None:
        """Mention text arrives with the `<@...>` prefix; matching without stripping it sends commands to the model."""
        queue = FakeJobQueue()
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router,
            tmp_path=tmp_path, replies=replies,
        )

        ingress.handle_app_mention(mention_event(text="<@U_BOT> !ping"))

        assert replies == [("C1", "1.0", "pong")]
        assert queue.enqueued == []

    def test_the_body_with_the_mention_removed_enters_the_queue(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path
        )

        ingress.handle_app_mention(mention_event(text="<@U_BOT> 배포 상태 알려줘"))

        assert queue.enqueued[0].text == "배포 상태 알려줘"

    def test_a_mention_that_called_someone_else_stays_in_the_queue(self, listener, admin_router, tmp_path) -> None:
        """Stripping every mention would hide who was addressed, so only the bot's own mention is removed."""
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path
        )

        ingress.handle_app_mention(mention_event(text="<@U_BOT> <@U9> 에게 물어봐"))

        assert queue.enqueued[0].text == "<@U9> 에게 물어봐"


class TestSwallowedExceptionIsRecorded:
    def test_queue_registration_failure_is_left_in_log(
        self, listener, admin_router, tmp_path, caplog
    ) -> None:
        """A swallowed exception makes a lost request look exactly like no request at all."""
        queue = FakeJobQueue(raise_on_enqueue=True)
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path
        )

        with caplog.at_level("ERROR", logger="slack_cli_agent.core.ingress"):
            ingress.handle_app_mention(mention_event())

        assert any("큐 저장소 장애" in r.message or r.exc_info for r in caplog.records)


class TestIntakeExceedsRetryLimit:
    """Intake must pass the retry cap along; without it an always-failing request revives on every redelivery."""

    def test_the_upper_bound_is_passed_along_with_the_registration(
        self, tmp_path: Path, listener: EventListener, admin_router: AdminRouter
    ) -> None:
        queue = FakeJobQueue()
        service = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router,
            tmp_path=tmp_path, job_max_attempts=3,
        )
        service.handle_app_mention(mention_event())
        assert queue.enqueue_limits == [3]

    def test_passes_as_no_restriction_if_upper_bound_not_given(
        self, tmp_path: Path, listener: EventListener, admin_router: AdminRouter
    ) -> None:
        queue = FakeJobQueue()
        service = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
        )
        service.handle_app_mention(mention_event())
        assert queue.enqueue_limits == [0]


class TestMentionsInsertedByBotAreAlsoAccepted:
    """Keeping events that carry bot_id is the contract; loop risk is handled when sending, not on intake."""

    def test_mention_with_bot_id_also_enters_queue(
        self, listener: EventListener, admin_router: AdminRouter, tmp_path: Path
    ) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path
        )

        event = mention_event() | {"bot_id": "B_OTHER"}
        ingress.handle_app_mention(event)

        assert len(queue.enqueued) == 1

    def test_treats_same_as_mention_human_put_in(
        self, listener: EventListener, admin_router: AdminRouter, tmp_path: Path
    ) -> None:
        """bot_id must not change the queued item, or probe traffic would behave unlike real traffic."""
        human_queue, bot_queue = FakeJobQueue(), FakeJobQueue()
        make_ingress(
            listener=listener, queue=human_queue, admin_router=admin_router, tmp_path=tmp_path
        ).handle_app_mention(mention_event())
        make_ingress(
            listener=listener, queue=bot_queue, admin_router=admin_router, tmp_path=tmp_path
        ).handle_app_mention(mention_event() | {"bot_id": "B_OTHER"})

        human, bot = human_queue.enqueued[0], bot_queue.enqueued[0]
        assert (bot.channel, bot.ts, bot.text) == (human.channel, human.ts, human.text)


class recording_budget:
    """Records how often the lock budget is entered and how deep."""

    def __init__(self) -> None:
        self.depth = 0
        self.entered_times = 0

    @contextmanager
    def __call__(self) -> Iterator[None]:
        self.depth += 1
        self.entered_times += 1
        try:
            yield
        finally:
            self.depth -= 1


class TestIntakePathLockBudget:
    """If the socket thread blocks waiting on a lock, later events pile up behind it."""

    def test_loading_is_done_within_the_budget(self, tmp_path: Path, listener: EventListener) -> None:
        budget = recording_budget()

        class budget_check_queue(FakeJobQueue):
            def enqueue(self, ctx: RequestContext, max_attempts: int = 0) -> bool:
                assert budget.depth == 1, "적재가 예산 밖에서 돌았다"
                return super().enqueue(ctx, max_attempts=max_attempts)

        queue = budget_check_queue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]),
            tmp_path=tmp_path, lock_budget=budget,
        )
        ingress.handle_app_mention(mention_event())
        assert len(queue.enqueued) == 1
        assert budget.entered_times >= 1

    def test_standby_status_lookup_stays_within_budget(self, tmp_path: Path, listener: EventListener) -> None:
        """It shares the same connection and lock, so leaving it outside the budget defeats the budget."""
        budget = recording_budget()
        seen_depth: list[int] = []

        class budget_check_queue(FakeJobQueue):
            def blocked_on_thread(self, thread_ts: str, message_ts: str) -> bool:
                seen_depth.append(budget.depth)
                return False

        queue = budget_check_queue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]),
            tmp_path=tmp_path, lock_budget=budget,
        )
        ingress.handle_app_mention(mention_event())
        assert seen_depth == [1]

    def test_admin_command_verdict_is_also_made_within_budget(self, tmp_path: Path, listener: EventListener) -> None:
        """The verdict writes to the claim ledger, so outside the budget the socket thread blocks on that lock."""
        budget = recording_budget()
        seen_depth: list[int] = []

        class depth_checking_verdict:
            def handled(self, ctx: RequestContext) -> bool:
                seen_depth.append(budget.depth)
                return False

        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=AdminRouter([]),
            tmp_path=tmp_path, lock_budget=budget,
        )
        ingress._admin = depth_checking_verdict()  # type: ignore[assignment]
        ingress.handle_app_mention(mention_event())
        assert seen_depth == [1]

    def test_without_budget_just_runs(self, tmp_path: Path, listener: EventListener) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]),
            tmp_path=tmp_path,
        )
        ingress.handle_app_mention(mention_event())
        assert len(queue.enqueued) == 1

    def test_slow_loading_leaves_a_warning(self, tmp_path: Path, listener: EventListener, caplog) -> None:
        clock_time = [100.0]

        class slow_queue(FakeJobQueue):
            def enqueue(self, ctx: RequestContext, max_attempts: int = 0) -> bool:
                clock_time[0] += 2.0
                return super().enqueue(ctx, max_attempts=max_attempts)

        queue = slow_queue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]),
            tmp_path=tmp_path,
        )
        ingress._clock = lambda: clock_time[0]  # type: ignore[assignment]
        with caplog.at_level(logging.WARNING):
            ingress.handle_app_mention(mention_event())
        assert any("적재가 오래" in r.message for r in caplog.records), caplog.text

    def test_fast_load_leaves_no_warning(self, tmp_path: Path, listener: EventListener, caplog) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]),
            tmp_path=tmp_path,
        )
        with caplog.at_level(logging.WARNING):
            ingress.handle_app_mention(mention_event())
        assert not any("적재가 오래" in r.message for r in caplog.records)


class TestMarkerFailureAfterLoading:
    """A failed mark lookup after a successful enqueue was logged as an intake failure."""

    def test_does_not_write_intake_failure_even_if_the_marker_fails(
        self, tmp_path: Path, listener: EventListener, caplog
    ) -> None:
        class lookup_blocked_queue(FakeJobQueue):
            def blocked_on_thread(self, thread_ts: str, message_ts: str) -> bool:
                raise RuntimeError("잠겨 있다")

        queue = lookup_blocked_queue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]),
            tmp_path=tmp_path,
        )
        with caplog.at_level(logging.WARNING):
            ingress.handle_app_mention(mention_event())
        assert len(queue.enqueued) == 1
        assert not any("요청 접수 실패" in r.message for r in caplog.records), caplog.text
        assert any("표식" in r.message for r in caplog.records), caplog.text

    def test_no_failure_guidance_is_sent_even_if_the_marker_fails(
        self, tmp_path: Path, listener: EventListener
    ) -> None:
        class lookup_blocked_queue(FakeJobQueue):
            def blocked_on_thread(self, thread_ts: str, message_ts: str) -> bool:
                raise RuntimeError("잠겨 있다")

        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=lookup_blocked_queue(), admin_router=AdminRouter([]),
            tmp_path=tmp_path, replies=replies,
        )
        ingress.handle_app_mention(mention_event())
        assert replies == []


class TestWhenAdminCommandClaimFailed:
    """The command is not run here, and the dedup record alone would block redelivery and lose it for good."""

    class unoccupiable_verdict:
        def handled(self, ctx: RequestContext) -> bool:
            from slack_cli_agent.admin.admission import ClaimUnavailable

            raise ClaimUnavailable("DB 오류")

    def test_the_duplicate_prevention_record_is_cleared(self, tmp_path: Path, listener: EventListener) -> None:
        dedup = DeduplicationTracker()
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=AdminRouter([]),
            tmp_path=tmp_path, dedup=dedup,
        )
        ingress._admin = self.unoccupiable_verdict()  # type: ignore[assignment]
        event = mention_event()
        ingress.handle_app_mention(event)
        assert dedup.already_seen_event(event["channel"], event["ts"]) is False

    def test_asks_to_be_called_again(self, tmp_path: Path, listener: EventListener) -> None:
        sending: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=AdminRouter([]),
            tmp_path=tmp_path, replies=sending,
        )
        ingress._admin = self.unoccupiable_verdict()  # type: ignore[assignment]
        ingress.handle_app_mention(mention_event())
        assert sending and "다시" in sending[0][2]

    def test_not_put_in_the_queue(self, tmp_path: Path, listener: EventListener) -> None:
        """Falling through to the model would run an unauthorized command as a model request."""
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]), tmp_path=tmp_path,
        )
        ingress._admin = self.unoccupiable_verdict()  # type: ignore[assignment]
        ingress.handle_app_mention(mention_event())
        assert queue.enqueued == []


class TestEmptyBodyPromptsFollowUp:
    """An empty body after the self mention is stripped must ask back instead of reaching the engine."""

    def test_only_calling_name_asks_back_and_does_not_enqueue(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router,
            tmp_path=tmp_path, replies=replies,
        )

        ingress.handle_app_mention(mention_event(text="<@U_BOT>   "))

        assert replies == [("C1", "1.0", NoticeCatalog().render(NoticeKey.ASK_WHAT))]
        assert queue.enqueued == []

    def test_accepted_as_is_if_body_present(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router,
            tmp_path=tmp_path, replies=replies,
        )

        ingress.handle_app_mention(mention_event())

        assert replies == []
        assert len(queue.enqueued) == 1

    def test_attachment_only_mention_is_taken_in_without_asking_back(
        self, listener, admin_router, tmp_path
    ) -> None:
        """A voice memo usually arrives with an empty body, so an attachment alone counts as a request."""
        queue = FakeJobQueue()
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router,
            tmp_path=tmp_path, replies=replies,
        )

        ingress.handle_app_mention(mention_event(
            text="<@U_BOT>", files=[{"name": "voice.m4a", "mimetype": "audio/mp4"}],
        ))

        assert replies == []
        assert len(queue.enqueued) == 1


class TestGuidanceGivenDuringRestart:
    def test_guidance_goes_out_while_restarting(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router,
            tmp_path=tmp_path, replies=replies, is_shutting_down=lambda: True,
        )

        ingress.handle_app_mention(mention_event())

        assert ("C1", "1.0", NoticeCatalog().render(NoticeKey.RESTART)) in replies
        # The queue outlives the process, so the next worker picks this job up instead of dropping it.
        assert len(queue.enqueued) == 1

    def test_normally_does_not_go_out(self, listener, admin_router, tmp_path) -> None:
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, replies=replies,
        )

        ingress.handle_app_mention(mention_event())

        assert replies == []
