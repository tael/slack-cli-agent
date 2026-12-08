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
        sleep=lambda _초: None,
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
    def test_멘션_이벤트가_큐에_들어간다(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path)

        ingress.handle_app_mention(mention_event())

        assert len(queue.enqueued) == 1
        assert queue.enqueued[0].channel == "C1"
        assert queue.enqueued[0].ts == "1.0"

    def test_같은_이벤트가_두_번_오면_큐에_한_번만_들어간다(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path)

        ingress.handle_app_mention(mention_event())
        ingress.handle_app_mention(mention_event())

        assert len(queue.enqueued) == 1

    def test_EventListener가_None을_돌려준_이벤트는_큐에_안_들어간다(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path)

        # A channel message with no mention and no thread parent makes from_message return None.
        ingress.handle_message({"channel": "C1", "user": "U1", "ts": "1.0", "text": "그냥 잡담"})

        assert queue.enqueued == []


class TestReactionMark:
    def test_큐에_새로_들어가면_접수_표식이_달린다(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        client = FakeWebClient()
        reactions = ReactionMarker(client)
        ingress = make_ingress(
            listener=listener, queue=queue, reactions=reactions,
            admin_router=admin_router, tmp_path=tmp_path,
        )

        ingress.handle_app_mention(mention_event())

        assert client.reaction_add_calls == [("C1", "1.0", "eyes")]

    def test_앞선_요청이_없으면_대기_표식을_안_단다(self, listener, admin_router, tmp_path) -> None:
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

    def test_같은_스레드에_앞선_요청이_있으면_대기_표식이_달린다(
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

    def test_enqueue가_False를_돌려주면_리액션을_안_단다(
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


class Test접근_판정:
    def test_소유자는_미등록_채널에서도_통과한다(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            channels=make_channels(tmp_path, NO_CHANNELS),
        )

        ingress.handle_app_mention(mention_event(channel="C9", user="U_OWNER"))

        assert len(queue.enqueued) == 1

    def test_미등록_채널의_제삼자_멘션은_접수하지_않고_소유자를_부른다(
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

    def test_미등록_채널의_봇_멘션은_소유자를_부르지_않는다(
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

    def test_봇_자신이_미등록_채널에_초대되면_소유자를_부른다(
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

    def test_소유자가_봇을_초대하면_부르지_않는다(self, listener, admin_router, tmp_path) -> None:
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

    def test_등록된_채널의_제삼자는_통과한다(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            channels=make_channels(tmp_path, {"C1": {"name": "테스트"}}),
        )

        ingress.handle_app_mention(mention_event(channel="C1", user="U1"))

        assert len(queue.enqueued) == 1

    def test_소유자가_아닌_DM은_무시된다(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
            replies=replies,
        )

        ingress.handle_message(dm_event(user="U1"))

        assert queue.enqueued == []
        assert replies == []

    def test_등록된_DM이라도_소유자가_아니면_무시된다(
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

    def test_소유자_DM은_통과한다(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
        )

        ingress.handle_message(dm_event(user="U_OWNER"))

        assert len(queue.enqueued) == 1

    def test_미등록_채널의_제삼자는_관리_명령도_못_쓴다(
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


class Test소유자_호출로_채널이_등록된다:
    """With the access check alone and this missing, unregistered channels go completely silent."""

    def test_소유자가_부르면_등록되고_그때만_안내가_나간다(
        self, listener, admin_router, tmp_path
    ) -> None:
        channels = make_channels(tmp_path, NO_CHANNELS)
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, replies=replies, channels=channels,
        )

        ingress.handle_app_mention(mention_event(channel="C9", user="U_OWNER"))

        등록 = channels.get("C9")
        assert 등록 is not None
        assert 등록.name == "이름-C9"
        assert replies == [("C9", "1.0", NoticeCatalog().render(NoticeKey.JOINED))]

    def test_이미_등록된_채널에서는_안내가_안_나간다(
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
        남은것 = channels.get("C1")
        assert 남은것 is not None and 남은것.name == "테스트", "기존 설정을 덮어쓰면 안 된다"

    def test_소유자의_DM은_등록하지_않는다(self, listener, admin_router, tmp_path) -> None:
        channels = make_channels(tmp_path, NO_CHANNELS)
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, replies=replies, channels=channels,
        )

        ingress.handle_message(dm_event(user="U_OWNER"))

        assert channels.channel_ids() == []
        assert replies == []

    def test_관리_명령은_채널을_등록하지_않는다(self, listener, admin_router, tmp_path) -> None:
        """Admin command handling runs before registration, so a command alone never registers a channel."""
        channels = make_channels(tmp_path, NO_CHANNELS)
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, channels=channels,
        )

        ingress.handle_app_mention(mention_event(channel="C9", user="U_OWNER", text="!ping"))

        assert channels.channel_ids() == []


class TestAdminCommand:
    def test_관리_명령은_큐에_안_들어가고_그_자리에서_답한다(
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
    def test_리액션_이벤트는_큐에_안_들어가고_콜백으로_넘어간다(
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

    def test_점검은_이벤트_처리기_밖에서_돈다(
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

    def test_미등록_채널의_리액션도_콜백까지는_간다(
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

    def test_대상이_아닌_이모지는_콜백이_안_불린다(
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
    def test_register_뒤_dispatch로_실제_분배_경로가_동작한다(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path)
        gateway = SlackGateway(client=FakeWebClient())

        ingress.register(gateway)
        gateway.dispatch("app_mention", mention_event())

        assert len(queue.enqueued) == 1


class Test에이전트패널:
    """The agent panel sends this event when a thread opens; subscribing without dispatch opens an empty panel."""

    def test_register_뒤_에이전트_스레드_시작이_패널로_간다(
        self, listener, admin_router, tmp_path
    ) -> None:
        본것: list[dict] = []

        class Fake패널:
            def thread_started(self, event):
                본것.append(dict(event))

        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, assistant=Fake패널(),
        )
        gateway = SlackGateway(client=FakeWebClient())
        ingress.register(gateway)

        열림 = {"assistant_thread": {"channel_id": "D1", "user_id": "U_OWNER"}}
        gateway.dispatch("assistant_thread_started", 열림)

        assert 본것 == [열림]

    def test_소유자가_아닌_사람의_패널에는_인사하지_않는다(
        self, listener, admin_router, tmp_path
    ) -> None:
        """The panel is a DM: greeting a non-owner advertises the bot while every later message is ignored."""
        본것: list[dict] = []

        class Fake패널:
            def thread_started(self, event):
                본것.append(dict(event))

        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, assistant=Fake패널(),
        )

        ingress.handle_assistant_thread_started(
            {"assistant_thread": {"channel_id": "D1", "user_id": "U1"}}
        )

        assert 본것 == []

    def test_패널이_없으면_아무_일도_하지_않는다(self, listener, admin_router, tmp_path) -> None:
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
    def test_큐_등록이_예외를_내도_이벤트_수신_루프가_죽지_않는다(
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


class Test적재가_실패한_요청:
    """Slack acks first: a failed enqueue revives only via redelivery, which a dedup mark would block."""

    def test_적재가_실패하면_같은_이벤트를_다시_받아_처리한다(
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

    def test_적재가_한_번_실패해도_그_자리에서_다시_시도한다(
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

    def test_끝까지_실패하면_스레드에_알린다(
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

    def test_관리_명령은_되돌리지_않는다(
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

    def test_첨부_저장이_실패해도_접수_실패로_다룬다(
        self, listener, admin_router, tmp_path
    ) -> None:
        """Attachment saving runs before enqueue, so a failure there dropped the request with no mark or notice."""
        replies: list[tuple[str, str, str]] = []

        class 터지는첨부(AttachmentStore):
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
            attachments=터지는첨부(), replies=replies,
        )

        ingress.handle_app_mention(mention_event(ts="1.0", files=[{"url_private": "u", "name": "a.png"}]))

        assert replies, "첨부 저장 실패를 알리지 않았다"

    def test_재접수에_성공하면_실패_표식을_지운다(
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

    def test_실패한_적_없으면_표식을_지우러_가지_않는다(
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

    def test_적재에_성공하면_재전달을_계속_막는다(
        self, listener, admin_router, tmp_path
    ) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path
        )

        ingress.handle_app_mention(mention_event(ts="1.0"))
        ingress.handle_app_mention(mention_event(ts="1.0"))

        assert len(queue.enqueued) == 1

    def test_이미_큐에_있어_False가_와도_재전달을_막는다(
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
    def test_첨부가_있으면_저장하고_경로를_컨텍스트에_반영한다(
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

    def test_일부_다운로드_실패는_missed_files_로_남는다(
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


class Test멘션이_붙은_관리_명령:
    def test_이름을_부르며_준_관리_명령도_동작한다(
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

    def test_멘션을_지운_본문이_큐에_들어간다(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path
        )

        ingress.handle_app_mention(mention_event(text="<@U_BOT> 배포 상태 알려줘"))

        assert queue.enqueued[0].text == "배포 상태 알려줘"

    def test_남을_부른_멘션은_큐에_남는다(self, listener, admin_router, tmp_path) -> None:
        """Stripping every mention would hide who was addressed, so only the bot's own mention is removed."""
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path
        )

        ingress.handle_app_mention(mention_event(text="<@U_BOT> <@U9> 에게 물어봐"))

        assert queue.enqueued[0].text == "<@U9> 에게 물어봐"


class Test삼킨_예외를_기록한다:
    def test_큐_등록_실패가_로그에_남는다(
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


class Test접수가_재시도상한을_넘긴다:
    """Intake must pass the retry cap along; without it an always-failing request revives on every redelivery."""

    def test_등록에_상한이_함께_넘어간다(
        self, tmp_path: Path, listener: EventListener, admin_router: AdminRouter
    ) -> None:
        queue = FakeJobQueue()
        service = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router,
            tmp_path=tmp_path, job_max_attempts=3,
        )
        service.handle_app_mention(mention_event())
        assert queue.enqueue_limits == [3]

    def test_상한을_안_주면_제한없음으로_넘어간다(
        self, tmp_path: Path, listener: EventListener, admin_router: AdminRouter
    ) -> None:
        queue = FakeJobQueue()
        service = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
        )
        service.handle_app_mention(mention_event())
        assert queue.enqueue_limits == [0]


class Test봇이_넣은_멘션도_받는다:
    """Keeping events that carry bot_id is the contract; loop risk is handled when sending, not on intake."""

    def test_bot_id_가_붙은_멘션도_큐에_들어간다(
        self, listener: EventListener, admin_router: AdminRouter, tmp_path: Path
    ) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path
        )

        event = mention_event() | {"bot_id": "B_OTHER"}
        ingress.handle_app_mention(event)

        assert len(queue.enqueued) == 1

    def test_사람이_넣은_멘션과_같게_다룬다(
        self, listener: EventListener, admin_router: AdminRouter, tmp_path: Path
    ) -> None:
        """bot_id must not change the queued item, or probe traffic would behave unlike real traffic."""
        사람큐, 봇큐 = FakeJobQueue(), FakeJobQueue()
        make_ingress(
            listener=listener, queue=사람큐, admin_router=admin_router, tmp_path=tmp_path
        ).handle_app_mention(mention_event())
        make_ingress(
            listener=listener, queue=봇큐, admin_router=admin_router, tmp_path=tmp_path
        ).handle_app_mention(mention_event() | {"bot_id": "B_OTHER"})

        사람, 봇 = 사람큐.enqueued[0], 봇큐.enqueued[0]
        assert (봇.channel, 봇.ts, 봇.text) == (사람.channel, 사람.ts, 사람.text)


class 기록하는예산:
    """Records how often the lock budget is entered and how deep."""

    def __init__(self) -> None:
        self.깊이 = 0
        self.들어간_횟수 = 0

    @contextmanager
    def __call__(self) -> Iterator[None]:
        self.깊이 += 1
        self.들어간_횟수 += 1
        try:
            yield
        finally:
            self.깊이 -= 1


class Test접수경로의_잠금예산:
    """If the socket thread blocks waiting on a lock, later events pile up behind it."""

    def test_적재를_예산_안에서_한다(self, tmp_path: Path, listener: EventListener) -> None:
        예산 = 기록하는예산()

        class 예산확인큐(FakeJobQueue):
            def enqueue(self, ctx: RequestContext, max_attempts: int = 0) -> bool:
                assert 예산.깊이 == 1, "적재가 예산 밖에서 돌았다"
                return super().enqueue(ctx, max_attempts=max_attempts)

        queue = 예산확인큐()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]),
            tmp_path=tmp_path, lock_budget=예산,
        )
        ingress.handle_app_mention(mention_event())
        assert len(queue.enqueued) == 1
        assert 예산.들어간_횟수 >= 1

    def test_대기_여부_조회도_예산_안에서_한다(self, tmp_path: Path, listener: EventListener) -> None:
        """It shares the same connection and lock, so leaving it outside the budget defeats the budget."""
        예산 = 기록하는예산()
        본_깊이: list[int] = []

        class 예산확인큐(FakeJobQueue):
            def blocked_on_thread(self, thread_ts: str, message_ts: str) -> bool:
                본_깊이.append(예산.깊이)
                return False

        queue = 예산확인큐()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]),
            tmp_path=tmp_path, lock_budget=예산,
        )
        ingress.handle_app_mention(mention_event())
        assert 본_깊이 == [1]

    def test_관리_명령_판정도_예산_안에서_한다(self, tmp_path: Path, listener: EventListener) -> None:
        """The verdict writes to the claim ledger, so outside the budget the socket thread blocks on that lock."""
        예산 = 기록하는예산()
        본_깊이: list[int] = []

        class 깊이보는판정:
            def handled(self, ctx: RequestContext) -> bool:
                본_깊이.append(예산.깊이)
                return False

        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=AdminRouter([]),
            tmp_path=tmp_path, lock_budget=예산,
        )
        ingress._admin = 깊이보는판정()  # type: ignore[assignment]
        ingress.handle_app_mention(mention_event())
        assert 본_깊이 == [1]

    def test_예산을_안_주면_그냥_돈다(self, tmp_path: Path, listener: EventListener) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]),
            tmp_path=tmp_path,
        )
        ingress.handle_app_mention(mention_event())
        assert len(queue.enqueued) == 1

    def test_적재가_오래_걸리면_경고를_남긴다(self, tmp_path: Path, listener: EventListener, caplog) -> None:
        시각 = [100.0]

        class 느린큐(FakeJobQueue):
            def enqueue(self, ctx: RequestContext, max_attempts: int = 0) -> bool:
                시각[0] += 2.0
                return super().enqueue(ctx, max_attempts=max_attempts)

        queue = 느린큐()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]),
            tmp_path=tmp_path,
        )
        ingress._clock = lambda: 시각[0]  # type: ignore[assignment]
        with caplog.at_level(logging.WARNING):
            ingress.handle_app_mention(mention_event())
        assert any("적재가 오래" in r.message for r in caplog.records), caplog.text

    def test_빠른_적재는_경고를_안_남긴다(self, tmp_path: Path, listener: EventListener, caplog) -> None:
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]),
            tmp_path=tmp_path,
        )
        with caplog.at_level(logging.WARNING):
            ingress.handle_app_mention(mention_event())
        assert not any("적재가 오래" in r.message for r in caplog.records)


class Test적재_뒤의_표식_실패:
    """A failed mark lookup after a successful enqueue was logged as an intake failure."""

    def test_표식이_실패해도_접수_실패로_적지_않는다(
        self, tmp_path: Path, listener: EventListener, caplog
    ) -> None:
        class 조회가_막힌큐(FakeJobQueue):
            def blocked_on_thread(self, thread_ts: str, message_ts: str) -> bool:
                raise RuntimeError("잠겨 있다")

        queue = 조회가_막힌큐()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]),
            tmp_path=tmp_path,
        )
        with caplog.at_level(logging.WARNING):
            ingress.handle_app_mention(mention_event())
        assert len(queue.enqueued) == 1
        assert not any("요청 접수 실패" in r.message for r in caplog.records), caplog.text
        assert any("표식" in r.message for r in caplog.records), caplog.text

    def test_표식이_실패해도_실패_안내를_보내지_않는다(
        self, tmp_path: Path, listener: EventListener
    ) -> None:
        class 조회가_막힌큐(FakeJobQueue):
            def blocked_on_thread(self, thread_ts: str, message_ts: str) -> bool:
                raise RuntimeError("잠겨 있다")

        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=조회가_막힌큐(), admin_router=AdminRouter([]),
            tmp_path=tmp_path, replies=replies,
        )
        ingress.handle_app_mention(mention_event())
        assert replies == []


class Test관리_명령_점유를_못_했을_때:
    """The command is not run here, and the dedup record alone would block redelivery and lose it for good."""

    class 점유불가판정:
        def handled(self, ctx: RequestContext) -> bool:
            from slack_cli_agent.admin.admission import ClaimUnavailable

            raise ClaimUnavailable("DB 오류")

    def test_중복_방지_기록을_지운다(self, tmp_path: Path, listener: EventListener) -> None:
        dedup = DeduplicationTracker()
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=AdminRouter([]),
            tmp_path=tmp_path, dedup=dedup,
        )
        ingress._admin = self.점유불가판정()  # type: ignore[assignment]
        event = mention_event()
        ingress.handle_app_mention(event)
        assert dedup.already_seen_event(event["channel"], event["ts"]) is False

    def test_다시_불러_달라고_알린다(self, tmp_path: Path, listener: EventListener) -> None:
        보냄: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=AdminRouter([]),
            tmp_path=tmp_path, replies=보냄,
        )
        ingress._admin = self.점유불가판정()  # type: ignore[assignment]
        ingress.handle_app_mention(mention_event())
        assert 보냄 and "다시" in 보냄[0][2]

    def test_큐에_넣지_않는다(self, tmp_path: Path, listener: EventListener) -> None:
        """Falling through to the model would run an unauthorized command as a model request."""
        queue = FakeJobQueue()
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=AdminRouter([]), tmp_path=tmp_path,
        )
        ingress._admin = self.점유불가판정()  # type: ignore[assignment]
        ingress.handle_app_mention(mention_event())
        assert queue.enqueued == []


class Test빈_본문은_되묻는다:
    """An empty body after the self mention is stripped must ask back instead of reaching the engine."""

    def test_이름만_부르면_되묻고_큐에_안_넣는다(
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

    def test_본문이_있으면_그대로_접수된다(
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

    def test_첨부만_있는_멘션은_되묻지_않고_접수된다(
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


class Test재시작_중에는_안내한다:
    def test_재시작_중이면_안내가_나간다(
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

    def test_평소에는_안_나간다(self, listener, admin_router, tmp_path) -> None:
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(), admin_router=admin_router,
            tmp_path=tmp_path, replies=replies,
        )

        ingress.handle_app_mention(mention_event())

        assert replies == []


class Test대기_안내:
    def _만든다(self, listener, admin_router, tmp_path, blocked: bool = True):
        replies: list[tuple[str, str, str]] = []
        ingress = make_ingress(
            listener=listener, queue=FakeJobQueue(blocked=blocked),
            admin_router=admin_router, tmp_path=tmp_path, replies=replies,
        )
        return ingress, replies

    def test_막힌_요청에_BUSY_를_한_번_보내고_쿨다운_안에는_다시_안_보낸다(
        self, listener, admin_router, tmp_path
    ) -> None:
        ingress, replies = self._만든다(listener, admin_router, tmp_path)
        clock = [100.0]
        ingress._clock = lambda: clock[0]
        busy = NoticeCatalog().render(NoticeKey.BUSY)

        ingress.handle_app_mention({**mention_event(ts="1.0"), "thread_ts": "1.0"})
        clock[0] += 10
        ingress.handle_app_mention({**mention_event(ts="2.0"), "thread_ts": "1.0"})

        assert [r for r in replies if r[2] == busy] == [("C1", "1.0", busy)]

    def test_쿨다운이_지나면_다시_보낸다(self, listener, admin_router, tmp_path) -> None:
        ingress, replies = self._만든다(listener, admin_router, tmp_path)
        clock = [100.0]
        ingress._clock = lambda: clock[0]
        busy = NoticeCatalog().render(NoticeKey.BUSY)

        ingress.handle_app_mention({**mention_event(ts="1.0"), "thread_ts": "1.0"})
        clock[0] += 301
        ingress.handle_app_mention({**mention_event(ts="2.0"), "thread_ts": "1.0"})

        assert len([r for r in replies if r[2] == busy]) == 2

    def test_막히지_않았으면_안_보낸다(self, listener, admin_router, tmp_path) -> None:
        ingress, replies = self._만든다(listener, admin_router, tmp_path, blocked=False)

        ingress.handle_app_mention(mention_event())

        assert replies == []

    def test_게시가_실패해도_적재는_끝난다(self, listener, admin_router, tmp_path) -> None:
        queue = FakeJobQueue(blocked=True)
        ingress = make_ingress(
            listener=listener, queue=queue, admin_router=admin_router, tmp_path=tmp_path,
        )

        def boom(channel: str, thread_ts: str, text: str) -> None:
            raise RuntimeError("슬랙 장애")

        ingress._reply = boom
        ingress.handle_app_mention(mention_event())

        assert len(queue.enqueued) == 1

    def test_추적_항목은_상한을_넘기지_않는다(self, listener, admin_router, tmp_path) -> None:
        ingress, _replies = self._만든다(listener, admin_router, tmp_path)

        for n in range(ingress._BUSY_TRACKED_MAX + 20):
            ingress._post_busy_notice(
                RequestContext(channel="C1", user="U1", ts=f"{n}.0", thread_ts=f"{n}.0", text="x")
            )

        assert len(ingress._busy_posted) == ingress._BUSY_TRACKED_MAX
