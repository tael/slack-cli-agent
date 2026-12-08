"""Periodically checks that owner_only_channels declarations match the real members.

An owner-only declaration is a fact at declaration time and silently drifts
when someone is invited later. Slow-request reports go to those channels, so a
drifted state is a leak.

Not part of the startup check: if the bot could not start while Slack lookups
fail, outage time would grow even when the config is right.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class OwnerOnlyFinding:
    """Lookup result for one channel declared owner-only.

    Clean when outsiders and error are both empty. A failed lookup is recorded only
    as error: a private channel the bot is not in fails the lookup, and reading
    that as a violation would warn on every correct setup.
    """

    channel: str
    outsiders: tuple[str, ...]
    error: str = ""


class OwnerOnlyChannelAudit:

    def __init__(
        self,
        *,
        channels: Sequence[str],
        owner_user_id: str,
        list_members: Callable[[str], Sequence[str]],
        is_bot: Callable[[str], bool],
        notify: Callable[[str], object] | None = None,
        controller_user_ids: Iterable[str] = (),
        user_name: Callable[[str], str] | None = None,
        channel_name: Callable[[str], str] | None = None,
    ) -> None:
        self._channels = tuple(channels)
        self._owner_user_id = owner_user_id
        # Controller bots are legitimate members of owner-only channels, so they do not count as a leak.
        self._insiders = frozenset((owner_user_id, *controller_user_ids))
        self._list_members = list_members
        self._is_bot = is_bot
        self._notify = notify
        self._user_name = user_name
        self._channel_name = channel_name
        self._last: tuple[OwnerOnlyFinding, ...] | None = None

    def findings(self) -> list[OwnerOnlyFinding]:
        found: list[OwnerOnlyFinding] = []
        for channel in self._channels:
            try:
                members = self._list_members(channel)
            except Exception as exc:  # noqa: BLE001
                found.append(OwnerOnlyFinding(channel=channel, outsiders=(), error=str(exc)))
                continue
            outsiders = tuple(sorted(
                member for member in members
                if member not in self._insiders and not self._is_bot(member)
            ))
            if outsiders:
                found.append(OwnerOnlyFinding(channel=channel, outsiders=outsiders))
        return found

    @staticmethod
    def _label(resolve: Callable[[str], str] | None, ident: str) -> str:
        name = ""
        if resolve is not None:
            try:
                name = (resolve(ident) or "").strip()
            except Exception as exc:  # noqa: BLE001
                log.warning("소유자 전용 채널 점검 이름 조회 실패 %s : %s", ident, exc)
        if not name or name == ident:
            name = "이름 미확인"
        return f"{name}({ident})"

    def check(self) -> None:
        """Runs once. An unchanged state is not announced again (the same warning every
        cycle goes unread); resolution is announced once.
        """
        current = tuple(self.findings())
        if self._last is not None and current == self._last:
            return
        resolved = self._last is not None and not current
        self._last = current

        if resolved:
            self._report("소유자 전용 채널 점검: 어긋남이 해소됐습니다")
            return
        for finding in current:
            if finding.error:
                self._report(
                    f"소유자 전용 채널 점검: {self._label(self._channel_name, finding.channel)} 의 멤버를 조회하지 "
                    f"못했습니다 ({finding.error}). 위반 여부는 판정 불가입니다"
                )
                continue
            people = ", ".join(self._label(self._user_name, u) for u in finding.outsiders)
            self._report(
                f"소유자 전용으로 선언된 {self._label(self._channel_name, finding.channel)} 에 "
                f"소유자와 봇이 아닌 사람이 있습니다: {people}. "
                "이 채널로 나가는 보고가 그 사람에게도 갑니다"
            )

    def _report(self, text: str) -> None:
        log.warning("%s", text)
        if self._notify is None:
            return
        try:
            self._notify(text)
        except Exception as exc:  # noqa: BLE001
            log.warning("소유자 전용 채널 점검 알림 발송 실패 : %s", exc)
