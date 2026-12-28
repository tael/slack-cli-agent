"""Turns a raw Slack event into a RequestContext, or decides it's not
one to act on.

- app_mention: always accepted
- message: DMs always accepted. In channels, only accepted for thread
  replies where the bot already has a foot in the thread — a mention
  is already handled by app_mention, so it isn't processed twice here
- reaction_added: only accepted when a registered emoji lands on this
  bot's own reply

Whether an unaddressed thread reply gets answered is decided by
`ResponsePolicy`, not here — this class only supplies the facts it needs
(the channel config and the thread state).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from slack_cli_agent.config.channel import ChannelConfig, ChannelRegistry
from slack_cli_agent.core.context import VIA_APP_KEY, RequestContext
from slack_cli_agent.guard.mentions import (
    PeerExchangeLimiter,
    calls_other_bot,
    talking_to_peer,
)
from slack_cli_agent.observability.audit import IncidentKind
from slack_cli_agent.session.awaiting import AwaitingPort
from slack_cli_agent.slack.blocks import event_body
from slack_cli_agent.slack.call_errors import SLACK_CALL_ERRORS
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.identity import BotIdentity
from slack_cli_agent.slack.message_kind import HUMAN_SUBTYPES, MessageKind, owner_via_app
from slack_cli_agent.slack.names import DEFAULT_BOT_RETRY_INTERVAL_SEC
from slack_cli_agent.slack.observe_log import ObserveLog, default_log_path
from slack_cli_agent.slack.policy import ResponsePolicy, ThreadState, addresses_someone_else

log = logging.getLogger(__name__)


class EventListener:
    def __init__(
        self,
        client: Any,
        channel_registry: ChannelRegistry,
        gate: ResponseGate,
        identity: BotIdentity,
        awaiting: AwaitingPort | None = None,
        is_bot: Callable[[str], bool] | None = None,
        peer_limiter: PeerExchangeLimiter | None = None,
        clock: Callable[[], float] = time.monotonic,
        # How long a bot_id whose bots.info lookup failed twice in a row
        # stays un-retried.
        bot_user_retry_interval_sec: float = DEFAULT_BOT_RETRY_INTERVAL_SEC,
        audit: Callable[..., None] | None = None,
        # Without it a message this bot skips in a thread it already joined
        # carries no mark and looks undelivered.
        mark_silent: Callable[[str, str], None] | None = None,
        # Called once per run of denials, when a thread first goes past the
        # peer cap.
        peer_limit_notice: Callable[[Mapping[str, Any], int], None] | None = None,
        # A message the owner sends through a connected app arrives with that
        # app's bot_id but the owner's user id. Without this it reads as a bot
        # post and is dropped without a trace.
        owner_user_id: str = "",
    ) -> None:
        self._owner_user_id = owner_user_id
        self._bus_dir: Path | None = None
        self._bus_dir_warned = False
        self._observe_log = ObserveLog()
        self._client = client
        self._channels = channel_registry
        self._gate = gate
        self._awaiting = awaiting
        self._peer_limiter = peer_limiter
        self._audit = audit or (lambda *_a, **_k: None)
        self._mark_silent = mark_silent
        self._peer_limit_notice = peer_limit_notice
        self._identity = identity
        self._kind = MessageKind()
        self._policy = ResponsePolicy(gate)
        self._bot_users: dict[str, str] = {}
        self._bot_user_failed_at: dict[str, float] = {}
        self._clock = clock
        self._bot_user_retry_interval_sec = bot_user_retry_interval_sec
        self._is_bot = is_bot or (lambda _user_id: False)

    def set_bus_dir(self, bus_dir: Path) -> None:
        """Base directory for observe-only logs of channels without event_log."""
        self._bus_dir = bus_dir

    def _bot_user_id(self, bot_id: str) -> str:
        """The bot user behind a bot_id-only message.

        A bot that posts with chat:write.customize arrives with bot_id and no
        user field; bots.info maps the bot_id back to its user.

        An empty user drops the asker mention from the reply, so the bot that
        called never sees the answer. A failure is therefore asked once more
        on the spot, and if that fails too it is throttled, not cached.
        """
        if not bot_id:
            return ""
        if bot_id in self._bot_users:
            return self._bot_users[bot_id]
        last = self._bot_user_failed_at.get(bot_id)
        if last is not None and self._clock() - last < self._bot_user_retry_interval_sec:
            return ""
        for _attempt in range(2):
            try:
                info = self._client.bots_info(bot=bot_id)
            except SLACK_CALL_ERRORS as exc:  # a lookup failure (including rate limiting) is retried, not raised
                log.warning("봇 사용자 ID 조회 실패 : %s : %s", bot_id, exc)
                continue
            user_id = str((info.get("bot") or {}).get("user_id") or "")
            self._bot_users[bot_id] = user_id
            self._bot_user_failed_at.pop(bot_id, None)
            return user_id
        self._bot_user_failed_at[bot_id] = self._clock()
        return ""

    def _context_from_event(
        self, event: Mapping[str, Any], *, unaddressed: bool, is_dm: bool
    ) -> RequestContext:
        ts = event.get("ts") or ""
        return RequestContext(
            channel=event.get("channel") or "",
            user=event.get("user") or self._bot_user_id(event.get("bot_id") or ""),
            ts=ts,
            thread_ts=event.get("thread_ts") or ts,
            # A peer bot's rich post carries only a one-line notification
            # preview in `text`; its tables and lists are in the blocks.
            text=(event_body(event) if event.get("bot_id") else event.get("text")) or "",
            files=tuple(event.get("files") or ()),
            unfurl_attachments=tuple(event.get("attachments") or ()),
            unaddressed=unaddressed,
            is_direct_message=is_dm,
            from_bot=bool(event.get("bot_id")),
            bot_id=str(event.get("bot_id") or ""),
            extra={VIA_APP_KEY: True} if event.get(VIA_APP_KEY) else {},
        )

    def _observed(self, event: Mapping[str, Any]) -> bool:
        """Whether the channel is observe-only; logs the post if its sender is allowed.

        Checked before any turn is built, so no path (mention, top-level,
        thread, bot post) reaches a reply or a progress write.
        """
        channel = event.get("channel") or ""
        config = self._channels.get(channel) if channel else None
        if config is None or not config.observe_only:
            return False
        user = event.get("user") or ""
        bot_id = event.get("bot_id") or ""
        owner = self._owner_user_id
        allowed = (
            (bool(owner) and user == owner)
            or (bool(user) and user in config.allowed_senders)
            or (bool(bot_id) and bot_id in config.allowed_senders)
        )
        if allowed:
            if config.event_log:
                self._observe_log.append(event, Path(config.event_log).expanduser())
            elif self._bus_dir is not None:
                self._observe_log.append(event, default_log_path(self._bus_dir, channel))
            elif not self._bus_dir_warned:
                self._bus_dir_warned = True
                log.warning("observe_only 채널에 event_log 도 기본 로그 디렉터리도 없어 기록하지 않는다 : %s", channel)
        return True

    def from_app_mention(self, event: Mapping[str, Any]) -> RequestContext | None:
        if self._observed(event):
            return None
        event = self._owner_via_app(event)
        # Slack's app_mention trigger guarantees the mention for anything
        # arriving straight off the socket, but a replayed or reconstructed
        # event does not, so a bot-authored event still has to name this bot.
        if event.get("bot_id"):
            # The body, not just `text`: a rich post's `text` is only its
            # notification preview, and the mention may sit in its blocks.
            if not self._identity.is_mentioned(event_body(event)):
                log.info(
                    "봇 명의 멘션을 버린다 : 신원 미확인 또는 이 봇을 부르지 않음 : %s:%s (신원 확인=%s)",
                    event.get("channel"), event.get("ts"), self._identity.known,
                )
                return None
            if self._peer_limiter is not None and not self._peer_limiter.allowed(
                self._thread_key(event), event.get("channel") or "",
                user=event.get("user") or "", bot_id=event.get("bot_id") or "",
            ):
                self._audit(
                    IncidentKind.PEER_TURN_LIMIT.value, channel=event.get("channel") or "",
                    thread_ts=self._thread_key(event), message_ts=event.get("ts") or "",
                )
                limiter = self._peer_limiter
                if (
                    self._peer_limit_notice is not None
                    and limiter.count(self._thread_key(event)) == limiter.limit + 1
                ):
                    try:
                        self._peer_limit_notice(event, limiter.limit)
                    except Exception:
                        log.exception("봇끼리 한도 알림을 보내지 못했다 : %s", event.get("ts"))
                return None
        elif self._peer_limiter is not None:
            self._peer_limiter.reset(self._thread_key(event))
        return self._context_from_event(event, unaddressed=False, is_dm=False)

    def _silent_mark(self, event: Mapping[str, Any]) -> None:
        if self._mark_silent is None:
            return
        try:
            self._mark_silent(event.get("channel") or "", event.get("ts") or "")
        except Exception:  # a reaction must not cost the skip row
            log.warning("넘김 표식을 달지 못했다 : %s:%s", event.get("channel"), event.get("ts"), exc_info=True)

    def _sampled_context(
        self, config: ChannelConfig | None, event: Mapping[str, Any], bot_asked: bool
    ) -> RequestContext | None:
        """The unaddressed context, or None when the channel's `reply_ratio` drops it."""
        exempt = self._is_owner_post(event) or bot_asked or bool(event.get("files"))
        if not self._policy.sampled(config, exempt=exempt):
            self._audit_skip(IncidentKind.RATIO_SKIPPED, event, bot_asked)
            return None
        return self._context_from_event(event, unaddressed=True, is_dm=False)

    def _is_owner_post(self, event: Mapping[str, Any]) -> bool:
        return bool(self._owner_user_id) and event.get("user") == self._owner_user_id

    def _audit_skip(self, kind: IncidentKind, event: Mapping[str, Any], bot_asked: bool) -> None:
        self._audit(
            kind.value, channel=event.get("channel") or "",
            thread_ts=str(event.get("thread_ts") or ""), user=event.get("user") or "",
            message_ts=event.get("ts") or "", question=(event.get("text") or "")[:200],
            bot_asked=bot_asked,
        )

    @staticmethod
    def _thread_key(event: Mapping[str, Any]) -> str:
        """The thread a peer exchange is counted against — its root when the
        message is a reply, else the message's own ts (the root it opens)."""
        return str(event.get("thread_ts") or event.get("ts") or "")

    def _thread_state(self, channel: str, thread_ts: str) -> tuple[bool, bool, bool, bool]:
        """(joined, bot_asked, talking_to_peer, root_self).

        `joined`: has the bot already spoken in this thread.
        `bot_asked`: was its last message there left awaiting a reply.
        `talking_to_peer`: did a human's last address in this thread name a
        different bot, not this one.
        `root_self`: did this bot open the thread (its message is the root).
        """
        try:
            # Without `oldest`, Slack returns the root plus the newest `limit`
            # replies in ascending order, so one page is enough.
            replies = self._client.conversations_replies(
                channel=channel, ts=thread_ts, limit=30
            )
        except SLACK_CALL_ERRORS:  # treat a lookup failure (including rate limiting) as not joined
            return False, False, False, False
        msgs = replies.get("messages", [])
        joined = any(self._identity.is_self(m) for m in msgs)
        last_self = next((m for m in reversed(msgs) if self._identity.is_self(m)), None)
        asked = self._gate.asked_back(last_self.get("text") if last_self else "")
        # The live check reads the posted body, which no longer carries the
        # `[[ASK]]` tag; fall back to the persisted flag for a turn that
        # asked only through the tag, or whose question predates a restart.
        if not asked and self._awaiting is not None:
            asked = self._awaiting.is_awaiting(channel, thread_ts)
        peer_talk = talking_to_peer(msgs, is_bot=self._is_bot, self_id=self._identity.user_id)
        root_self = bool(msgs) and msgs[0].get("ts") == thread_ts and self._identity.is_self(msgs[0])
        return joined, asked, peer_talk, root_self

    #: Subtypes a bot's own post can carry and still be a request.
    _BOT_POST_SUBTYPES = frozenset({"bot_message"})

    def _named_only_in_blocks(self, event: Mapping[str, Any]) -> bool:
        """Whether this bot is named in the message's blocks but not in its
        `text`.

        Slack derives app_mention from `text`, so a rich post whose mention
        sits only in its blocks raises no app_mention. A mention in `text` is
        left to app_mention, so the same message is not taken twice.
        """
        if not event.get("blocks") or self._identity.is_self(event):
            return False
        if event.get("bot_id"):
            subtype = event.get("subtype")
            if subtype and subtype not in self._BOT_POST_SUBTYPES | HUMAN_SUBTYPES:
                return False
        elif not self._kind.is_human(event):
            return False
        return not self._identity.is_mentioned(
            event.get("text") or ""
        ) and self._identity.is_mentioned(event_body(event))

    def _owner_via_app(self, event: Mapping[str, Any]) -> Mapping[str, Any]:
        return owner_via_app(event, owner_user_id=self._owner_user_id, is_self=self._identity.is_self)

    def from_message(self, event: Mapping[str, Any]) -> RequestContext | None:
        if self._observed(event):
            return None
        return self._message_context(event)

    def _message_context(self, event: Mapping[str, Any]) -> RequestContext | None:
        event = self._owner_via_app(event)
        if event.get("channel_type") != "im" and self._named_only_in_blocks(event):
            return self.from_app_mention(event)
        if not self._kind.is_human(event):
            return None

        if event.get("channel_type") == "im":
            return self._context_from_event(event, unaddressed=False, is_dm=True)

        # Reset before the early returns below, so a filtered human turn
        # still clears the count.
        if self._peer_limiter is not None:
            self._peer_limiter.reset(self._thread_key(event))

        channel = event.get("channel") or ""
        thread_ts = event.get("thread_ts")
        text = event.get("text") or ""
        if not thread_ts:
            # A self-mention is app_mention's to handle; a message naming
            # another bot is that bot's. A post opening with a person's
            # mention is addressed to that person, owner's post included,
            # so only the named person answers it.
            config = self._channels.get(channel)
            if (
                self._policy.answers_top_level(config)
                and not self._identity.is_mentioned(text)
                and not calls_other_bot(self._is_bot, self._identity.user_id, text)
                and not addresses_someone_else(text)
            ):
                return self._sampled_context(config, event, False)
            return None

        if self._identity.is_mentioned(text):
            # app_mention already handles mentions; don't process this twice.
            return None

        # ResponsePolicy's `addresses_someone_else` only catches a leading
        # mention; a bot named anywhere in the text is that bot's to answer.
        if calls_other_bot(self._is_bot, self._identity.user_id, text):
            return None

        config = self._channels.get(channel)
        # Checked before the thread lookup below, which costs a Slack API call.
        if not self._policy.considers(config):
            return None

        joined, bot_asked, peer_talk, _root_self = self._thread_state(channel, thread_ts)
        # In an unregistered channel nothing is written for anyone but the owner:
        # the bot may have joined the thread only to refuse a stranger.
        may_mark = config is not None or (
            bool(self._owner_user_id) and event.get("user") == self._owner_user_id
        )
        # A reply to this bot's own question still belongs to it even if an
        # earlier turn addressed a peer.
        if peer_talk and not bot_asked:
            self._audit_skip(IncidentKind.PEER_SKIPPED, event, bot_asked)
            if joined and may_mark:
                self._silent_mark(event)
            return None
        has_files = bool(event.get("files"))
        if not self._policy.answers(
            config, text, ThreadState(joined, bot_asked), has_files=has_files
        ):
            # Only where the bot already spoke: elsewhere every passing
            # remark in a registered channel would get a row.
            if joined:
                self._audit_skip(IncidentKind.GATE_SKIPPED, event, bot_asked)
                # Marked only when the vocabulary filter itself drops the
                # message, not on the other refusals here.
                if may_mark and not self._gate.worth_answering(text, bot_asked, has_files=has_files):
                    self._silent_mark(event)
            return None
        return self._sampled_context(config, event, bot_asked)

    def from_reaction(
        self, event: Mapping[str, Any], allowed: frozenset[str]
    ) -> tuple[str, str, str, str] | None:
        """Extracts (emoji, channel, message ts, reactor) from a
        reaction event, or None if it's not one to act on.
        """
        reaction = event.get("reaction")
        if reaction not in allowed:
            return None
        item = event.get("item") or {}
        if item.get("type") != "message":
            return None
        # Fails closed while identity is unknown: with nothing to compare
        # item_user against, an emoji on any message would be accepted.
        if not self._identity.user_id:
            return None
        if event.get("item_user") != self._identity.user_id:
            return None
        if event.get("user") == self._identity.user_id:
            return None
        return reaction, item.get("channel") or "", item.get("ts") or "", event.get("user") or ""

