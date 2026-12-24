"""Assembly of the ingress service, admin admission and welcome service."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from slack_cli_agent.slack.call_errors import SLACK_CALL_ERRORS

from ...admin.admission import AdminAdmission
from ...admin.command import AdminContext
from ...admin.defaults import default_admin_commands
from ...admin.router import AdminRouter
from ...auth.policy import DEFAULT_EFFORT
from ...auth.principal import Principal, TrustLevel
from ...config.channel import trusted_delegate_checker
from ...engine.tool_selection import ToolSelection
from ...plugin.base import BotPlugin
from ...plugin.hooks import (
    event_callbacks,
)
from ...prompt.library import PromptLibrary
from ...reliability.dedup import DeduplicationTracker
from ...review.engine_adapter import ReviewEngineCaller
from ...session.awaiting import SqliteAwaitingStore
from ...slack.assistant import DEFAULT_GREETING, AssistantPanel
from ...slack.gate import ResponseGate
from ...slack.listener import EventListener
from ...slack.mentions import SelfMentionStripper
from ...slack.review_ports import (
    SlackPermalinks,
)
from ...welcome.plugin import WelcomePlugin
from ...welcome.service import WelcomeService
from ...welcome.store import WelcomeStore
from ..access import RequestAccess, SelfMembership
from ..context import RequestContext
from ..fast_ack_wiring import fast_ack_for
from ..ingress import IngressService
from ..spawn import ThreadTaskSpawner
from ..steering import SteeringIntake, SteeringPorts
from ..unregistered import UnregisteredNoticeLog

if TYPE_CHECKING:
    from ..application import Application

log = logging.getLogger(__name__)


def _with_bus_dir(listener: EventListener, bus_dir: Path) -> EventListener:
    listener.set_bus_dir(bus_dir)
    return listener


class IngressWiring:
    def __init__(self, app: Application) -> None:
        self._app = app

    def admin_router(self) -> AdminRouter:
        app = self._app
        commands = default_admin_commands(app._notices)
        commands.extend(c for p in app._hook_plugins() for c in p.admin_commands())
        return AdminRouter(commands)

    def hook_plugins(self) -> tuple[BotPlugin, ...]:
        """Profile plugins plus the core modules built on the same hooks:
        the welcome. Kept out of `plugins`, which lists what the profile
        loaded."""
        app = self._app
        welcome = app._once("_welcome", lambda: WelcomePlugin(app._channels, app.welcome_service))
        return (*app._plugins, welcome)

    def welcome_service(self) -> WelcomeService:
        """A read-only turn: it looks the joiner up and writes one post; the
        post itself goes through the publisher. Owner tools cut to the
        read-only set, but the general model and effort: any joiner starts
        one."""
        app = self._app

        def build() -> WelcomeService:
            owner = Principal(
                user_id=app._profile.owner_user_id,
                channel="",
                trust=TrustLevel.OWNER,
                is_direct_message=False,
            )
            caller = ReviewEngineCaller(
                invoker=app.engine_invoker,
                profile=app._profile,
                workdir=app._profile.work_root,
                system_prompt="슬랙 채널에 올릴 환영 글을 쓴다. 사용자 메시지의 지시를 따른다.",
                model=app._profile.primary_engine.model,
                effort=DEFAULT_EFFORT,
                tools=ToolSelection.allow(app.tool_policy().tool_list_for(owner, readonly=True)),
            )
            app._welcome_caller = caller
            library = PromptLibrary(app._profile.paths.prompts)
            return WelcomeService(
                store=WelcomeStore(app._database),
                client=app._client,
                channels=app._channels,
                publisher=app.publisher(),
                run=lambda prompt: caller.run(prompt, None, False),
                template=lambda: library.text("welcome"),
                self_user_id=lambda: app.identity.user_id,
                audit=app.audit().record,
            )

        return app._once("_welcome_service", build)

    def admin_admission(self) -> AdminAdmission:
        """Built once and shared: the socket path and catch-up have to reach
        the same decision, and two instances would drift."""
        app = self._app

        def build() -> AdminAdmission:
            return AdminAdmission(
                router=app._admin_router(),
                context_builder=app._admin_context,
                reply=app._reply,
                thread_reply=lambda c, t, m: app.publisher().post(c, t, m, rich=False, flat=False),
                markers=app.reactions(),
                claims=app.admin_claims(),
                owner=app._claim_owner,
            )

        return app._once("_admin", build)

    def admin_context(self, ctx: RequestContext) -> AdminContext:
        app = self._app
        return AdminContext(
            principal=app.access_policy.principal_for(ctx.channel, ctx.user),
            channel=ctx.channel,
            thread_ts=ctx.thread_ts,
            channels=app._channels,
            profile=app._profile,
            text=ctx.text,
        )

    def reply(self, channel: str, thread_ts: str, message: str) -> None:
        app = self._app
        # Plain text always; top level on a flat_reply channel (thread replies use thread_reply).
        config = app._channels.get(channel)
        flat = bool(config and config.flat_reply)
        app.publisher().post(channel, thread_ts, message, rich=False, flat=flat)

    def notify_peer_limit(self, event: Mapping[str, Any], limit: int) -> None:
        """Posts one line to the troubleshoot channel when a thread's
        bot-to-bot exchange first goes past the cap and this bot stops answering.

        Stopping at the cap is fine; being dropped silently is not.
        """
        app = self._app
        target = app._profile.troubleshoot_channel
        if not target:
            return
        channel = str(event.get("channel") or "")
        ts = str(event.get("ts") or "")
        thread = str(event.get("thread_ts") or ts)
        link = ""
        try:
            link = str(app._client.chat_getPermalink(channel=channel, message_ts=ts).get("permalink") or "")
        except SLACK_CALL_ERRORS:
            log.exception("한도 알림용 permalink 를 받지 못했다 : %s %s", channel, ts)
        sender = str(event.get("user") or event.get("bot_id") or "")
        who = f"<@{sender}>" if sender.startswith("U") else (sender or "다른 봇")
        text = (
            f"봇끼리 주고받기가 한도 {limit}턴을 넘어 {app._profile.display_name}가 <#{channel}> 스레드에서 "
            f"더 답하지 않고 멈췄습니다. 마지막 요청은 {who} 가 보냈습니다. "
            "사람이 스레드에 한 번 말하면 횟수가 다시 시작됩니다." + (f"\n{link}" if link else f"\nthread_ts={thread}")
        )
        app._client.chat_postMessage(channel=target, text=text, unfurl_links=False)

    def ingress(self) -> IngressService:
        app = self._app

        def build() -> IngressService:
            spawner = ThreadTaskSpawner()
            reactions = app.reactions()
            service = IngressService(
                listener=_with_bus_dir(EventListener(
                    client=app._client,
                    channel_registry=app._channels,
                    gate=ResponseGate(),
                    identity=app.identity,
                    # Lets an unaddressed short approval land as an
                    # answer when the bot's prior turn marked the thread
                    # awaiting — including across a restart, or when the turn
                    # signalled only through the (now-stripped) [[ASK]] tag.
                    awaiting=SqliteAwaitingStore(app._database),
                    # Activates the bot-aware gates: a message naming only
                    # other bots, or an unaddressed reply that follows a
                    # human's address to a peer, is left to that bot.
                    is_bot=app._bot_users.is_bot,
                    owner_user_id=app._profile.owner_user_id or "",
                    # Caps bot-to-bot roundtrips in a thread, reset when a
                    # human speaks, so two bots can't wake each other
                    # forever if the outgoing mention-strip ever misses.
                    peer_limiter=app._peer_exchange,
                    audit=app.audit().record,
                    # One Slack call off the handler thread, after the skip row.
                    mark_silent=lambda channel, ts: spawner.spawn(
                        f"넘김표식:{channel}:{ts}",
                        lambda: reactions.mark_skipped(channel, ts),
                    ),
                    peer_limit_notice=app._notify_peer_limit,
                ), app._profile.data_dir / "bus"),
                # The one place the access check runs. Catch-up needs no second
                # one: it only sweeps channels that are already registered
                # (channel_ids()), which every user passes anyway.
                access=RequestAccess(
                    policy=app.access_policy,
                    channels=app._channels,
                    channel_name=app._channel_names(),
                    notices=app._notices,
                    reply=app._reply,
                    owner_user_id=app._profile.owner_user_id,
                    bot_name=app._profile.display_name,
                    membership=SelfMembership(lambda: app.identity.user_id, app._profile.state_dir),
                    notice_log=UnregisteredNoticeLog(app._profile.paths.unregistered_channels),
                    notify_owner=app._notify_owner if app._profile.owner_user_id else None,
                    permalink=SlackPermalinks(app._client).permalink,
                    audit=app.audit().record,
                ),
                strip_self_mention=SelfMentionStripper(app.identity).remove_self,
                dedup=DeduplicationTracker(),
                queue=app.queue(),
                reactions=reactions,
                attachments=app.attachments(),
                admin=app._admin_admission(),
                reply=app._reply,
                allowed_reactions=app.allowed_reactions(),
                on_reaction=app.on_reaction,
                spawn=spawner,
                notices=app._notices,
                is_shutting_down=lambda: app._shutting_down,
                extra_handlers=event_callbacks(
                    app._hook_plugins(),
                    ThreadTaskSpawner(),
                    app.concurrency_slots(),
                    app._settings.request_timeout_sec,
                    policy=app.access_policy,
                    self_user_id=lambda: app.identity.user_id,
                ),
                dm_reply=app._dm_reply_callback(),
                dm_attempt=app._dm_attempt_callback(),
                fast_ack=fast_ack_for(app, spawner),
                # The handler runs on one of slack-sdk's ten pool threads, so a
                # long lock wait here delays every event behind it.
                lock_budget=lambda: app.database.latency_budget(app._settings.ingress_lock_budget_sec),
                # failed jobs get resurrected via re-registration; capping attempts
                # keeps a permanently-failing request from reviving on every redelivery
                job_max_attempts=app._settings.job_max_attempts,
                assistant=AssistantPanel(
                    client=app._client,
                    reply=app._reply,
                    greeting=app._profile.agent_greeting or DEFAULT_GREETING,
                    prompts=app._profile.agent_prompts,
                ),
            )
            if app._settings.mid_turn_steering:
                service.set_steering(SteeringIntake(
                    SteeringPorts(
                        queue=app.queue(),
                        policy=app.access_policy,
                        channel_config=app._channels.get,
                        # The same judgment PeerExchangeLimiter uses for a trusted bot.
                        trusted=trusted_delegate_checker(app._profile.trusted_delegate_bots, app._channels.get),
                        awaiting=SqliteAwaitingStore(app._database).is_awaiting,
                    ),
                    app._profile.paths.steering,
                ))
            return service

        return app._once("_ingress", build)
