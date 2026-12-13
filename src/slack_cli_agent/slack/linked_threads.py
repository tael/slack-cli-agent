"""Reads the threads a message links to, so the prompt carries the evidence
instead of relying on the model to go open the link itself.

Each entry carries read_ok separately from the body, because a failed read and
a thread with nothing to transcribe both produce an empty body and the section
tells the model something different about each.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from .attachments import unfurl_matches
from .blocks import block_text
from .permalinks import SlackLink, parse_slack_links
from .transcript import TranscriptRead

log = logging.getLogger(__name__)


def _unfurl_body(attachment: Mapping[str, Any]) -> str:
    """An unfurled message's body: its blocks flattened, else the preview.

    Slack puts the shared message's blocks either on the attachment itself or
    under `message_blocks[].message.blocks`; both are read before `text`.
    """
    blocks: list[Any] = list(attachment.get("blocks") or [])
    for mb in attachment.get("message_blocks") or ():
        if isinstance(mb, Mapping):
            blocks.extend((mb.get("message") or {}).get("blocks") or [])
    parts = [p for p in (block_text(b) for b in blocks) if p]
    body = "\n".join(parts).strip()
    return body or str(attachment.get("text") or attachment.get("fallback") or "")


class ThreadTranscript(Protocol):
    def read_thread(
        self, channel: str, thread_ts: str, before_ts: str | float | None
    ) -> TranscriptRead: ...


@dataclass(frozen=True)
class LinkedThread:
    name: str
    body: str
    read_ok: bool


class LinkedThreadReader:
    def __init__(
        self,
        transcript: ThreadTranscript,
        channel_name: Callable[[str], str],
        max_links: int = 3,
        owner_transcript: ThreadTranscript | None = None,
        owner_channel_name: Callable[[str], str] | None = None,
    ) -> None:
        self._transcript = transcript
        self._channel_name = channel_name
        self._max_links = max_links
        # A private conversation the bot was not invited to gives channel_not_found with the bot token,
        # but opens if the owner is a member. Using it on a non-owner turn would carry owner-only
        # conversation into that person's reply.
        self._owner_transcript = owner_transcript
        self._owner_channel_name = owner_channel_name

    def of(
        self,
        text: str,
        self_channel: str = "",
        attachments: Sequence[Mapping[str, Any]] = (),
        *,
        as_owner: bool = False,
        self_thread: str = "",
    ) -> tuple[LinkedThread, ...]:
        """`attachments` is the triggering event's own unfurl attachments (not
        the linked thread's), used only when the live read fails — e.g. a
        public channel the bot was never invited to shares a message whose
        link Slack already unfurled for us."""
        blocks: list[LinkedThread] = []
        # The cap applies to the links found, not to the ones kept, so a
        # self-link doesn't pull a further link into the window.
        for link in parse_slack_links(text)[: self._max_links]:
            # A link back into this very thread is already attached as past history.
            # Another thread or a top-level message of the same channel is not, so
            # it is read like any other link. Without self_thread the whole channel
            # counts as this conversation (the old behaviour).
            if self_channel and link.channel == self_channel and (
                not self_thread or link.thread_ts == self_thread
            ):
                continue
            read = self._read_of(self._transcript, link.channel, link.thread_ts)
            name = self._name_of(self._channel_name, link.channel)
            if not read.read_ok and as_owner:
                if self._owner_transcript is None:
                    log.warning(
                        "소유자 턴이지만 소유자 세션이 설정되지 않아 다시 읽지 않았다 : %s",
                        link.channel,
                    )
                elif link.channel.startswith("D"):
                    log.info("개인 대화 링크라 소유자 세션으로 읽지 않는다 : %s", link.channel)
                else:
                    read = self._read_of(self._owner_transcript, link.channel, link.thread_ts)
                    if read.read_ok and name == link.channel and self._owner_channel_name:
                        name = self._name_of(self._owner_channel_name, link.channel)
            body, read_ok = read.body, read.read_ok
            if not read_ok:
                fallback = self._attachment_fallback(link, attachments)
                if fallback:
                    body, read_ok = fallback, True
            blocks.append(LinkedThread(name=name, body=body, read_ok=read_ok))
        return tuple(blocks)

    @staticmethod
    def _attachment_fallback(link: SlackLink, attachments: Sequence[Mapping[str, Any]]) -> str:
        for a in attachments or ():
            if not unfurl_matches(a, link.channel, link.thread_ts):
                continue
            # A rich message's unfurl keeps its full body in blocks and only a
            # preview in `text`.
            body = _unfurl_body(a)
            if body:
                return body
        return ""

    @staticmethod
    def _name_of(resolve: Callable[[str], str], channel: str) -> str:
        try:
            return resolve(channel) or channel
        except Exception:  # noqa: BLE001 - a name lookup failure falls back to the id
            return channel

    @staticmethod
    def _read_of(transcript: ThreadTranscript, channel: str, thread_ts: str) -> TranscriptRead:
        try:
            return transcript.read_thread(channel, thread_ts, None)
        except Exception as exc:  # noqa: BLE001 - a failed read must not block the reply
            log.warning("링크된 스레드를 읽지 못했다 : %s %s", channel, exc)
            return TranscriptRead(body="", read_ok=False)
