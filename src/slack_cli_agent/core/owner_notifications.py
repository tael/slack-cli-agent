"""Owner and admin-channel notifications, split out of Application."""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Any

from .errors import AgentError

if TYPE_CHECKING:
    from ..config.profile import Profile
    from ..reliability.pending_report import PendingReportStore
    from ..slack.publisher import MessagePublisher

log = logging.getLogger(__name__)


class OwnerNotifications:
    """Mixin for Application: posts to the admin channel with the owner DM as fallback."""

    if TYPE_CHECKING:
        _profile: Profile
        _client: Any
        _owner_dm_channel: str
        _build_lock: threading.RLock

        def publisher(self) -> MessagePublisher: ...

        def pending_report(self) -> PendingReportStore: ...

    def _post_admin_threaded(
        self, thread_ts: str, text: str, blocks: list[dict[str, Any]] | None = None,
    ) -> str | None:
        """Admin channel first (threaded when thread_ts is set), then the
        owner DM, which has no thread to return. `blocks` (Block Kit, with
        `text` as the fallback line) goes to both."""
        channel = self._profile.troubleshoot_channel
        if channel:
            try:
                # The publisher reports a failed post as None rather than raising.
                publisher = self.publisher()
                if blocks:
                    ts = publisher.post_blocks(channel, thread_ts, text, blocks)
                else:
                    ts = publisher.post(channel, thread_ts, text, False)
                if ts:
                    return ts
            except Exception as exc:  # noqa: BLE001 — any Slack/network failure falls back to the owner DM
                log.warning("관리채널 스레드 알림 발송 실패, 소유자 DM 으로 보낸다 : %s", exc)
        self._post_owner_dm(text, blocks)
        return None

    def owner_dm_channel(self) -> str:
        """Resolves the owner's DM channel, opening it if the profile doesn't
        name one. Posting to an empty channel id fails with channel_not_found,
        and the pending-report retry then repeats that failure on every tick."""
        if self._profile.owner_dm:
            return self._profile.owner_dm
        if self._owner_dm_channel:
            return self._owner_dm_channel
        if not self._profile.owner_user_id:
            return ""
        with self._build_lock:
            if not self._owner_dm_channel:
                response = self._client.conversations_open(users=self._profile.owner_user_id)
                channel = ((response or {}).get("channel") or {}).get("id") or ""
                self._owner_dm_channel = str(channel)
            return self._owner_dm_channel

    def _post_owner_dm(self, text: str, blocks: list[dict[str, Any]] | None = None) -> None:
        channel = self.owner_dm_channel()
        if not channel:
            raise AgentError("소유자 DM 방을 찾지 못했다")
        if blocks:
            self.publisher().post_blocks(channel, "", text, blocks)
        else:
            self.publisher().post(channel, "", text, False)

    def _post_admin_or_owner(self, text: str) -> None:
        """Posts to the admin channel (troubleshoot_channel), falling back to
        the owner DM when it is unset or the post fails. Raises only when
        both fail.
        """
        channel = self._profile.troubleshoot_channel
        if channel:
            try:
                self.publisher().post(channel, "", text, False)
                return
            except Exception as exc:  # noqa: BLE001 — any Slack/network failure falls back to the owner DM
                log.warning("admin 채널 알림 발송 실패, 소유자 DM 으로 보낸다 : %s", exc)
        self._post_owner_dm(text)

    def _notify_owner(self, text: str) -> bool:
        """Notifies the owner — via the admin channel first, then the owner
        DM; returns whether it actually landed.

        On failure, saves the report to disk instead of just logging —
        this matters most exactly when reporting a restart, since the
        socket tends to be unstable at that moment. Returns False on the
        fallback so callers can't mistake a queued report for a delivered one.
        """
        try:
            self._post_admin_or_owner(text)
        except Exception as exc:  # noqa: BLE001 — failures range from Slack SDK errors to network errors; any of them should fall through to saving the report
            log.warning("소유자 알림 발송 실패, 보고를 남긴다 : %s", exc)
            self.pending_report().save(text)
            return False
        return True

    def _notify_admin(self, text: str) -> bool:
        return self._notify_owner(text)
