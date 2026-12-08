"""One-line status roster the bot selector uses.

The metrics collector sees a single bot; the selector must see all of them, so the cross-bot
concern lives here.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from pathlib import Path

from ..config.profile import Profile
from .metrics import bot_row, read_snapshot, snapshot_stale_after


class BotRoster:
    def __init__(
        self,
        search_dirs: Sequence[Path],
        *,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._search_dirs = [Path(p) for p in search_dirs]
        self._now = now

    def rows(self) -> list[dict[str, object]]:
        now = self._now()
        return [self._row(name, now) for name in Profile.discover(self._search_dirs)]

    def _row(self, name: str, now: float) -> dict[str, object]:
        try:
            profile = Profile.load(name, self._search_dirs)
        except Exception as exc:  # noqa: BLE001
            return {
                "name": name,
                "display_name": name,
                "engine": None,
                "available": False,
                "reason": f"프로필을 읽지 못했다: {exc}",
            }
        snapshot = read_snapshot(
            profile.paths.state_snapshot, now, snapshot_stale_after(profile)
        )
        return bot_row(profile, snapshot)
