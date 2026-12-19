"""Manages status reaction emoji.

    eyes              being handled now
    hourglass         queued behind an earlier request on the same thread
    white_check_mark  answered
    x                 failed
    zipper_mouth_face chose not to answer
    mag               handed off to a watch queue (not done)

eyes/hourglass/x survive a process crash, since none of them mean
"done" — recovery still treats them as unfinished. A human manually
adding white_check_mark counts the same way, as a manual override.

Reaction API failures don't propagate: one failed reaction shouldn't halt
the rest of processing. A failed add is logged at debug level, a failed remove
(other than no_reaction) at warning level: a mark that stays on reads as
unfinished work.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from slack_cli_agent.guard.watch import WATCH_MARK_EMOJI
from slack_cli_agent.slack.call_errors import SLACK_CALL_ERRORS

log = logging.getLogger(__name__)

SILENT_MARK_EMOJI = "zipper_mouth_face"
# A closed set so every silent mark can be listed in DONE_EMOJI; anything
# else falls back to zipper.
USER_STOPPED_REASON = "user_stopped"
SILENT_REASON_EMOJI: Mapping[str, str] = {
    "감사": "bow",
    "동의": "+1",
    "확인": "ok_hand",
    "타인": "speak_no_evil",
    "마무리": "wave",
    USER_STOPPED_REASON: "black_square_for_stop",
}
DONE_EMOJI = frozenset({"white_check_mark", SILENT_MARK_EMOJI, *SILENT_REASON_EMOJI.values()})


def silent_emoji(reason: str) -> str:
    return SILENT_REASON_EMOJI.get(reason, SILENT_MARK_EMOJI)
UNFINISHED_EMOJI = frozenset({"eyes", "hourglass", "x"})
"""Recovery does not read this — catchup.already_handled goes by DONE_EMOJI."""

STALE_ON_SETTLE = UNFINISHED_EMOJI | {WATCH_MARK_EMOJI}
"""What a final mark clears. The watch mark is unfinished too, so leaving it
on puts mag and x on the same message."""

# A human reacting with this emoji triggers a postmortem review of that reply.
POSTMORTEM_EMOJI = "dango"
DEBUG_TRACE_EMOJI = "brain"
FORMAT_REVIEW_EMOJI = "pencil2"


class ReactionMarker:
    def __init__(self, client: Any) -> None:
        self._client = client

    def add(self, channel: str, ts: str, name: str) -> None:
        try:
            self._client.reactions_add(channel=channel, timestamp=ts, name=name)
        except SLACK_CALL_ERRORS as exc:  # reactions are cosmetic; don't propagate per the module docstring
            log.debug("이모지 추가 실패 : %s %s:%s, %s", name, channel, ts, exc)

    def remove(self, channel: str, ts: str, name: str, *, quiet: bool = False) -> bool:
        """True when the emoji is known to be off the message.

        Slack answers no_reaction when it was never there, which is the state
        the caller wanted; anything else leaves it on and the caller has to be
        able to tell. `quiet` logs a failure at debug level, for a first try
        that the caller repeats.
        """
        try:
            self._client.reactions_remove(channel=channel, timestamp=ts, name=name)
        except SLACK_CALL_ERRORS as exc:  # reactions are cosmetic; don't propagate per the module docstring
            if "no_reaction" in str(exc):
                log.debug("이모지 제거 실패 : %s %s:%s, %s", name, channel, ts, exc)
                return True
            level = logging.DEBUG if quiet else logging.WARNING
            log.log(level, "이모지 제거 실패 : %s %s:%s, %s", name, channel, ts, exc)
            return False
        return True

    def current_marks(self, channel: str, ts: str) -> set[str] | None:
        """Reaction names on the message now, or None when they could not be read."""
        try:
            found = self._client.reactions_get(channel=channel, timestamp=ts)
        except SLACK_CALL_ERRORS as exc:  # reactions are cosmetic; don't propagate per the module docstring
            log.debug("이모지 조회 실패 : %s:%s, %s", channel, ts, exc)
            return None
        return self.reactions_on(found.get("message") or {})

    def mark_processing(self, channel: str, ts: str) -> None:
        self.add(channel, ts, "eyes")

    def clear_processing(self, channel: str, ts: str) -> None:
        self.remove(channel, ts, "eyes")

    def mark_waiting(self, channel: str, ts: str) -> None:
        """Only for a request that can't start yet. eyes and hourglass are
        mutually exclusive — adding this unconditionally put both on every
        request, which left hourglass meaning nothing."""
        self.add(channel, ts, "hourglass")

    def clear_waiting(self, channel: str, ts: str) -> None:
        """The wait is over — the request is being handled now."""
        self.remove(channel, ts, "hourglass")

    def _settle(self, channel: str, ts: str, mark: str) -> None:
        """Clears unfinished marks and applies the final one.

        Clears hourglass as well as eyes: a request that finished while
        still carrying the queued mark would look pending forever if the
        worker never got to clear it. Doesn't clear the mark being
        applied itself — x doubles as an unfinished mark, and clearing
        then re-adding it would cost an extra Slack call for nothing.
        """
        remaining = []
        for stale in sorted(STALE_ON_SETTLE):
            if stale == mark:
                continue
            if not self.remove(channel, ts, stale, quiet=True) and not self.remove(channel, ts, stale):
                remaining.append(stale)
        self.add(channel, ts, mark)
        if remaining:
            # The final mark goes on either way — a message with no mark at all
            # reads as untouched. But a leftover watch mark says the request is
            # still being followed up on, so it can't stay at debug level.
            log.warning(
                "미완료 표식이 남은 채 최종 표식을 달았다 : %s %s:%s, 남은 표식 %s",
                mark, channel, ts, ", ".join(remaining),
            )

    def mark_done(self, channel: str, ts: str) -> None:
        self._settle(channel, ts, "white_check_mark")

    def mark_failed(self, channel: str, ts: str) -> None:
        self._settle(channel, ts, "x")

    def mark_silent(self, channel: str, ts: str, reason: str = "") -> None:
        """Not answering is still a resolution — leave a trace of it."""
        self._settle(channel, ts, silent_emoji(reason))

    def mark_skipped(self, channel: str, ts: str) -> None:
        """A message skipped before any eyes went on: one add, no clearing.

        mark_silent also removes eyes, hourglass and x. A skipped message
        never carried them, so those removes are all no_reaction calls.
        """
        self.add(channel, ts, SILENT_MARK_EMOJI)

    def mark_watch(self, channel: str, ts: str) -> None:
        """Handed off to a watch queue isn't done — white_check_mark
        would exclude it from recovery's unfinished scan."""
        self._settle(channel, ts, WATCH_MARK_EMOJI)

    def clear_watch(self, channel: str, ts: str) -> bool:
        """Removes only the watch mark, leaving every other mark as it is."""
        return self.remove(channel, ts, WATCH_MARK_EMOJI)

    def mark_resolved_like(self, channel: str, ts: str, mark: str) -> None:
        """Applies the same resolution mark as another related
        request, clearing any unfinished mark first."""
        self._settle(channel, ts, mark)

    def reactions_on(self, msg: Mapping[str, Any]) -> set[str]:
        return {r.get("name") for r in (msg.get("reactions") or []) if r.get("name")}

    def already_handled(self, msg: Mapping[str, Any]) -> bool:
        """Whether this message has already been judged (white_check_mark or zipper_mouth_face)."""
        return bool(self.reactions_on(msg) & DONE_EMOJI)
