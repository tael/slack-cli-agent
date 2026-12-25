"""Whether an incoming request is answered at all, and the owner's automatic
channel registration that goes with it.

The check and the registration ship together on purpose -- the check alone
would silence every unregistered channel with no way back in.

The judgment itself is `AccessPolicy.accepts_request`; this class only pairs it
with the registration and the notice, which need Slack.

Someone other than the owner who calls or invites the bot in an unregistered
channel gets the owner called in that channel (`call_owner`), so that a refusal
there is not silent and the caller does not take the bot for broken. Every such
attempt is kept per person (for a later DM reply) and written to the audit log
as `unregistered_<kind>` with whether the owner was called.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..auth.policy import AccessPolicy
from ..auth.principal import TrustLevel
from ..config.channel import ChannelRegistry
from ..observability.audit import IncidentKind
from ..observability.notices import NoticeCatalog, NoticeKey
from ..reliability.channel_join import consume_self_join
from .channel_kind import is_direct_message_channel
from .unregistered import UnregisteredNoticeLog

log = logging.getLogger(__name__)

# (channel, thread_ts, body)
ReplyCallback = Callable[[str, str, str], None]
ChannelName = Callable[[str], str]
# (channel, ts) -> permalink, "" when Slack gives none
Permalink = Callable[[str, str], str]
AttemptKind = Literal["mention", "invite"]
# (kind, **fields), the shape of AuditLog.record.
AuditCallback = Callable[..., None]

_ATTEMPT_AUDIT_KIND: dict[str, IncidentKind] = {
    "mention": IncidentKind.UNREGISTERED_MENTION,
    "invite": IncidentKind.UNREGISTERED_INVITE,
}


@dataclass(frozen=True)
class SelfMembership:
    """Who this bot is in a channel, and which joins it made on its own."""

    user_id: Callable[[], str] = lambda: ""
    #: Where self-join marks are kept. None treats every join as someone else's invite.
    state_dir: Path | None = None

    def joined_by_itself(self, channel: str) -> bool:
        return self.state_dir is not None and consume_self_join(self.state_dir, channel)


class RequestAccess:
    def __init__(
        self,
        policy: AccessPolicy,
        channels: ChannelRegistry,
        channel_name: ChannelName,
        notices: NoticeCatalog,
        reply: ReplyCallback,
        owner_user_id: str = "",
        bot_name: str = "",
        membership: SelfMembership | None = None,
        # None leaves a refusal in an unregistered channel silent.
        notice_log: UnregisteredNoticeLog | None = None,
        # Slack does not notify a non-member mentioned in a private channel.
        notify_owner: Callable[[str], bool] | None = None,
        # None leaves the thread link out of the owner's DM.
        permalink: Permalink | None = None,
        # None writes no audit row for an attempt.
        audit: AuditCallback | None = None,
    ) -> None:
        self._policy = policy
        self._channels = channels
        self._channel_name = channel_name
        self._notices = notices
        self._reply = reply
        self._owner_user_id = owner_user_id
        self._bot_name = bot_name
        self._membership = membership or SelfMembership()
        self._notice_log = notice_log
        self._notify_owner = notify_owner
        self._permalink = permalink
        self._audit = audit

    def allows(self, channel: str, user: str, bot_id: str = "") -> bool:
        """The check itself says nothing; a mention in an unregistered channel
        is answered separately by `call_owner`. A bot listed by bot_id passes
        like one listed by user id."""
        principal = self._policy.principal_for(channel, user, bot_id=bot_id)
        if self._policy.accepts_request(principal):
            return True
        log.info("허용되지 않은 대화에서 온 요청이라 무시한다 : %s : %s", channel, user)
        return False

    def may_stop(self, channel: str, user: str, requester: str) -> bool:
        """Whether `user` may stop the turn `requester` started: the requester, the owner or a controller."""
        if not user:
            return False
        if user == requester:
            return True
        principal = self._policy.principal_for(channel, user)
        return principal.trust is TrustLevel.OWNER or principal.is_controller

    def register_owner_channel(self, channel: str, user: str, thread_ts: str, *, unaddressed: bool = False) -> None:
        """Registers the channel the owner just called in, so other people can
        use the bot there too. DMs are left out: every DM would otherwise land
        in the channel file, and a DM needs no registration to work.
        Only a mention registers, since registering opens the channel to others.
        """
        if unaddressed:
            return
        principal = self._policy.principal_for(channel, user)
        if principal.trust is not TrustLevel.OWNER or principal.is_direct_message:
            return
        if not self._channels.register(channel, self._channel_name(channel)):
            return
        log.info("소유자 호출로 채널을 등록했다 : %s", channel)
        try:
            self._reply(channel, thread_ts, self._notices.render(NoticeKey.JOINED))
        except Exception as exc:  # noqa: BLE001 - the channel is registered; losing the notice must not lose the request
            log.warning("채널 등록 안내를 보내지 못했다 : %s : %s", channel, exc)

    def self_join(self, event: Mapping[str, Any]) -> tuple[str, str] | None:
        """(channel, inviter) when the event is this bot joining a channel.
        An empty inviter means Slack did not say who invited it."""
        bot = self._membership.user_id()
        if not bot or event.get("subtype") != "channel_join" or event.get("user") != bot:
            return None
        return str(event.get("channel") or ""), str(event.get("inviter") or "")

    def call_owner(self, channel: str, user: str, thread_ts: str, kind: AttemptKind) -> None:
        """Calls the owner in an unregistered channel where someone else
        mentioned or invited the bot, at most once per channel per cooldown."""
        if self._notice_log is None or not self._owner_user_id:
            return
        if not channel or is_direct_message_channel(channel):
            return
        if self._channels.is_registered(channel):
            return
        # The bot joined this public channel itself to read a linked thread;
        # nobody invited it, so there is nobody to answer or to call the owner for.
        if kind == "invite" and self._membership.joined_by_itself(channel):
            log.info("읽으려고 직접 참여한 채널이라 미등록 안내를 올리지 않는다 : %s", channel)
            return
        if user:
            principal = self._policy.principal_for(channel, user)
            if principal.trust is TrustLevel.OWNER or principal.is_controller:
                return
        due = self._notice_log.record(channel, user, kind, self._channel_name(channel))
        self._record_attempt(kind, channel, user, due)
        if not due:
            log.info("미등록 채널 %s 시도(%s). 최근에 소유자를 불러 기록만 남긴다", channel, kind)
            return
        if kind == "invite":
            body = self._notices.render(
                NoticeKey.UNREGISTERED_INVITE,
                owner=self._owner_user_id,
                bot=self._bot_name,
                who=f"<@{user}>님이" if user else "누군가",
            )
        else:
            body = self._notices.render(
                NoticeKey.UNREGISTERED_MENTION,
                owner=self._owner_user_id,
                bot=self._bot_name,
                user=user,
            )
        try:
            self._reply(channel, thread_ts, body)
            log.info("미등록 채널 %s 에서 소유자를 불렀다 (%s)", channel, kind)
        except Exception as exc:  # noqa: BLE001 - a failed notice must not break event handling
            log.warning("미등록 채널 %s 에 안내를 올리지 못했다 : %s", channel, exc)
        if self._notify_owner is None:
            return
        text = self._notices.render(
            NoticeKey.UNREGISTERED_OWNER_DM,
            who=f"<@{user}>님이" if user else "누군가",
            channel=channel,
            name=self._channel_name(channel),
            bot=self._bot_name,
            action="초대했습니다" if kind == "invite" else "불렀습니다",
            thread=self._thread_line(channel, thread_ts),
        )
        try:
            self._notify_owner(text)
        except Exception as exc:  # noqa: BLE001 - a failed DM must not break event handling
            log.warning("소유자에게 미등록 채널 알림을 보내지 못했다 : %s", exc)

    def _thread_line(self, channel: str, thread_ts: str) -> str:
        """The owner's DM line pointing at the thread, so the owner need not look for it.

        An invite has no thread, and a failed lookup only drops the line.
        """
        if not thread_ts or self._permalink is None:
            return ""
        try:
            link = self._permalink(channel, thread_ts)
        except Exception as exc:  # noqa: BLE001 - the link is optional; the DM still goes out
            log.warning("미등록 채널 스레드 링크를 얻지 못했다 : %s", exc)
            return ""
        return f"- 스레드 : {link}\n" if link else ""

    def recent_unregistered_context(self, user: str) -> str:
        """Unregistered channels `user` recently called the bot in, as the
        `<recent_channels>` block for a DM reply. Empty when there are none."""
        if self._notice_log is None:
            return ""
        return self._notice_log.recent_context(user, self._channels.is_registered)

    def _record_attempt(self, kind: AttemptKind, channel: str, user: str, notified: bool) -> None:
        if self._audit is None:
            return
        try:
            self._audit(_ATTEMPT_AUDIT_KIND[kind], channel=channel, user=user, notified=notified)
        except Exception as exc:  # noqa: BLE001 - a lost audit row must not lose the notice
            log.warning("미등록 채널 시도를 감사 기록에 남기지 못했다 : %s : %s", channel, exc)
