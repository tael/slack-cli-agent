"""Rebuilds past conversation from Slack history.

Slack, not the Claude session file, is the source of truth for the
conversation — sessions expire, disconnect, or get reissued, but this
can always reconstruct from Slack.

Building the speaker display string lives in SpeakerNamer, shared with
LateAddendumChecker so both use the same judgment.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.observability.notices import NoticeCatalog
from slack_cli_agent.reliability.channel_join import mark_self_join
from slack_cli_agent.slack.call_errors import SLACK_CALL_ERRORS
from slack_cli_agent.slack.channel_context import ChannelRecentContext
from slack_cli_agent.slack.identity import BotIdentity
from slack_cli_agent.slack.mentions import CalledNames
from slack_cli_agent.slack.message_kind import MessageKind
from slack_cli_agent.slack.speaker import SpeakerNamer

from ..core.timezones import KST

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CurrentMessage:
    """The message being answered, with what the head needs to name its speaker.

    with_history takes this instead of a plain string so no caller can hand in
    a body with no speaker head: a subject-less Korean sentence then gets read
    with the speaker and the listener swapped.
    """

    ts: str
    user: str
    raw_text: str
    body: str


def transcript_head(when: str, who: str, called: tuple[str, ...] = ()) -> str:
    """The one place the `[time speaker -> called]` head is built. Past lines
    and the current message share it so the two forms cannot drift apart."""
    inner = f"{who} -> {', '.join(called)}" if called else who
    return f"[{when} {inner}]"


def _clock(ts: str | float) -> str:
    try:
        return datetime.fromtimestamp(float(ts), KST).strftime("%H:%M:%S")
    except (TypeError, ValueError):
        return "시각 불명"


@dataclass(frozen=True)
class TranscriptRead:
    """A read that failed and a thread with nothing to transcribe both produce
    an empty body. Callers that tell the model what happened need them apart."""

    body: str
    read_ok: bool


def rich_text_element_text(el: Mapping[str, Any]) -> str:
    kind = el.get("type")
    if kind == "text":
        return el.get("text") or ""
    if kind == "link":
        label = el.get("text") or ""
        url = el.get("url") or ""
        return f"[{label}]({url})" if label and label != url else url
    if kind == "user":
        return f"<@{el.get('user_id')}>"
    if kind == "usergroup":
        return f"<!subteam^{el.get('usergroup_id')}>"
    if kind == "channel":
        return f"<#{el.get('channel_id')}>"
    if kind == "emoji":
        return el.get("unicode_text") or f":{el.get('name')}:"
    if kind == "broadcast":
        return f"<!{el.get('range')}>"
    return ""


def rich_text_block_text(block: Mapping[str, Any]) -> str:
    lines = []
    for el in block.get("elements") or []:
        kind = el.get("type")
        if kind == "rich_text_section":
            body = "".join(rich_text_element_text(x) for x in el.get("elements") or [])
            if body.strip():
                lines.append(body.rstrip())
        elif kind == "rich_text_list":
            indent = "  " * (el.get("indent") or 0)
            ordered = el.get("style") == "ordered"
            for i, item in enumerate(el.get("elements") or [], 1):
                body = "".join(
                    rich_text_element_text(x) for x in item.get("elements") or []
                )
                mark = f"{i}." if ordered else "-"
                lines.append(f"{indent}{mark} {body}".rstrip())
        elif kind == "rich_text_quote":
            body = "".join(rich_text_element_text(x) for x in el.get("elements") or [])
            lines.append("> " + body)
        elif kind == "rich_text_preformatted":
            body = "".join(rich_text_element_text(x) for x in el.get("elements") or [])
            lines.append("```\n" + body + "\n```")
    return "\n".join(lines)


def blocks_to_text(blocks: Any) -> str:
    """Reconstructs the body text from a message's blocks.

    A rich-sent message only has a one-line notification preview in
    `text` — the real body is in `blocks`. Reading only `text` makes a
    past reply look truncated to one line.
    """
    out = []
    for block in blocks or []:
        kind = block.get("type")
        if kind == "header":
            head = (block.get("text") or {}).get("text") or ""
            if head:
                out.append("#" * (block.get("level") or 2) + " " + head)
        elif kind == "rich_text":
            body = rich_text_block_text(block)
            if body:
                out.append(body)
        elif kind in ("section", "markdown"):
            text_field = block.get("text")
            section_body = text_field.get("text") if isinstance(text_field, dict) else text_field
            if isinstance(section_body, str) and section_body:
                out.append(section_body)
        elif kind == "context":
            parts = [
                (e.get("text") or "") for e in block.get("elements") or []
                if isinstance(e, dict) and e.get("type") in ("mrkdwn", "plain_text")
            ]
            body = " ".join(p for p in parts if p)
            if body:
                out.append(body)
        elif kind == "divider":
            out.append("---")
        elif kind == "container":
            title = (block.get("title") or {}).get("text") or ""
            body = blocks_to_text(block.get("child_blocks"))
            card = "\n\n".join(p for p in (f"**{title}**" if title else "", body) if p)
            if card:
                out.append(card)
        elif kind == "table":
            for row in block.get("rows") or []:
                cells = [
                    rich_text_block_text(c) if isinstance(c, dict) else ""
                    for c in row or []
                ]
                out.append(" | ".join(cells))
    return "\n\n".join(out).strip()


def message_text(msg: Mapping[str, Any]) -> str:
    body = blocks_to_text(msg.get("blocks"))
    return body or (msg.get("text") or "")


class TranscriptBuilder:
    def __init__(
        self,
        client: Any,
        settings: RuntimeSettings,
        notices: NoticeCatalog,
        name_resolver: Callable[[str], str],
        identity: BotIdentity,
        bot_display_name: str = "",
        owner_user_id: str = "",
        group_resolver: Callable[[str], str] | None = None,
        # None leaves a self-join unmarked.
        state_dir: Path | None = None,
    ) -> None:
        self._state_dir = state_dir
        self._client = client
        self._settings = settings
        self._notices = notices
        # Self-message detection must use the same identity source everywhere.
        self._identity = identity
        # Speaker display delegates to the SpeakerNamer shared with
        # late_addendum, so both use the same judgment.
        self._speaker = SpeakerNamer(
            name_resolver=name_resolver,
            is_self=identity.is_self,
            bot_display_name=bot_display_name,
            owner_user_id=owner_user_id,
            owner_display_name="",
        )
        self._kind = MessageKind()
        self._recent = ChannelRecentContext(client, settings, notices, self._speaker, message_text)
        # The body stays as Slack sent it and the direction goes in the line
        # head. Rewriting the body makes the model copy that form into its own
        # reply, where a bare name does not link.
        self._called = CalledNames(name_resolver, group_resolver)

    def thread_transcript(
        self,
        channel: str,
        thread_ts: str,
        before_ts: str | float | None,
        scope: str = "thread",
        after_ts: str | float | None = None,
        exclude_self: bool = False,
    ) -> str:
        """Reads Slack history and formats it as a transcript with speaker labels.

        Pass after_ts to only include messages since then — used when
        continuing a session, to append what's new since the last
        read instead of re-reading the whole thread every time.

        exclude_self drops this bot's own messages. A resumed session already
        holds the replies it wrote, so reading them back sends the previous
        answer twice.
        """
        return self.read_thread(
            channel, thread_ts, before_ts, scope=scope, after_ts=after_ts, exclude_self=exclude_self,
        ).body

    def read_thread(
        self,
        channel: str,
        thread_ts: str,
        before_ts: str | float | None,
        scope: str = "thread",
        after_ts: str | float | None = None,
        exclude_self: bool = False,
    ) -> TranscriptRead:
        """thread_transcript plus whether the read itself succeeded."""
        limit = self._settings.history_max_msgs
        try:
            if scope == "channel":
                msgs = self._client.conversations_history(
                    channel=channel, limit=limit
                ).get("messages", [])
                msgs = list(reversed(msgs))
            else:
                oldest = f"{float(after_ts):.6f}" if after_ts else None
                msgs = self._read_replies_joining(channel, thread_ts, limit, oldest)
        except SLACK_CALL_ERRORS as exc:  # a failed history read falls back to empty rather than raising
            log.warning("대화록 조회 실패 : channel=%s scope=%s error=%s", channel, scope, exc)
            return TranscriptRead(body="", read_ok=False)

        lines = []
        for m in msgs:
            if not self._kind.is_transcribable(m):
                continue
            if before_ts and float(m.get("ts", 0)) >= float(before_ts):
                continue
            if after_ts and float(m.get("ts", 0)) <= float(after_ts):
                continue
            if exclude_self and self._identity.is_self(m):
                continue
            text = message_text(m).strip()
            # The notice check runs on the raw text: a notice may itself carry
            # mention markup, and rendering first would stop matching it.
            if not text or self._notices.is_notice(text):
                continue
            head = transcript_head(
                _clock(m.get("ts", 0)),
                self._speaker.speaker_of(m),
                self._called.called_in(text),
            )
            lines.append(f"{head}\n{text}")

        if not lines:
            return TranscriptRead(body="", read_ok=True)

        max_chars = self._settings.history_max_chars
        kept: list[str] = []
        total = 0
        for line in reversed(lines):
            total += len(line)
            if total > max_chars and kept:
                break
            kept.append(line)
        body = "\n\n".join(reversed(kept))
        dropped = len(lines) - len(kept)
        if dropped:
            body = f"[앞선 메시지 {dropped}건은 길이 상한으로 생략됨]\n\n{body}"
        return TranscriptRead(body=body, read_ok=True)

    def _read_replies_joining(
        self, channel: str, thread_ts: str, limit: int, oldest: str | None = None
    ) -> list[dict[str, Any]]:
        """Reads the replies; a public channel the bot is not in is joined once
        and read again. A private channel or a DM cannot be joined, so its
        error propagates and the read counts as failed."""
        try:
            return self._read_all_replies(channel, thread_ts, limit, oldest)
        except SLACK_CALL_ERRORS as exc:
            if "not_in_channel" not in str(exc) or not channel.startswith("C"):
                raise
            self._client.conversations_join(channel=channel)
            if self._state_dir is not None:
                mark_self_join(self._state_dir, channel)
            log.info("읽으려고 공개 채널에 참여했다 : %s", channel)
            return self._read_all_replies(channel, thread_ts, limit, oldest)

    def _read_all_replies(
        self, channel: str, thread_ts: str, limit: int, oldest: str | None = None
    ) -> list[dict[str, Any]]:
        """Follows conversations_replies' next_cursor so replies past the
        first page aren't lost. Slack pages arrive newest-first and repeat
        the parent on every page, so the result is deduplicated by ts and
        sorted oldest-first here; truncation downstream keeps the tail.
        Bounded by history_max_pages.
        `oldest` is inclusive so rounding it to 6 decimals drops no reply."""
        msgs: list[dict[str, Any]] = []
        seen: set[str] = set()
        cursor = ""
        for _ in range(max(1, self._settings.history_max_pages)):
            kwargs: dict[str, Any] = {"channel": channel, "ts": thread_ts, "limit": limit}
            if oldest:
                kwargs["oldest"] = oldest
                kwargs["inclusive"] = True
            if cursor:
                kwargs["cursor"] = cursor
            resp = self._client.conversations_replies(**kwargs)
            for m in resp.get("messages", []):
                ts = str(m.get("ts") or "")
                if ts and ts in seen:
                    continue
                seen.add(ts)
                msgs.append(m)
            if not resp.get("has_more"):
                break
            cursor = (resp.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                break
        msgs.sort(key=lambda m: float(m.get("ts") or 0))
        return msgs

    def recent_roots(
        self, channel: str, current_ts: str, exclude_ts: frozenset[str] = frozenset(), light: bool = False
    ) -> str:
        """Recent top-level posts of the channel as a reference block, or ""."""
        return self._recent.block(channel, current_ts, exclude_ts, light)

    def tag_current(self, current: CurrentMessage) -> str:
        """Puts the speaker head on the message being answered.

        The head carries the same form as a transcript line, so the prompt's
        "read the speaker off the first bracket" instruction holds whether or
        not the thread has history.
        """
        head = transcript_head(
            _clock(current.ts),
            self._speaker.speaker_of({"user": current.user, "ts": current.ts}),
            self._called.called_in(current.raw_text),
        )
        return f"{head}\n{current.body}"

    def with_history(self, transcript: str, current: CurrentMessage, recent: str = "") -> str:
        """Prepends past conversation ahead of the current message,
        with an explicit instruction not to re-answer it. recent is the channel
        block and sits ahead of the past conversation."""
        if not isinstance(current, CurrentMessage):
            # A plain string would reach the model with no speaker head.
            raise TypeError("with_history 는 CurrentMessage 를 받는다")
        tagged = self.tag_current(current)
        lead = f"{recent}\n\n" if recent else ""
        if not transcript:
            return f"{lead}{tagged}"
        # The hint sits right before the current message and stays conditional so
        # topic-switching questions are not dragged back.
        return lead + (
            "아래는 이 대화에서 지금까지 오간 말이다. 지난 말에는 다시 답하지 않고 지금 질문에만 답한다.\n"
            "대괄호 안이 시각과 그 말을 한 사람이다.\n\n"
            "===== 지난 대화 =====\n\n"
            f"{transcript}\n\n"
            "===== 여기까지가 지난 대화다 =====\n\n"
            "지금 질문이 짧거나 대상이 생략돼 있으면 먼저 위 대화에서 직전에 논의하던 주제에서 뜻을 찾는다. "
            "해석이 둘로 갈리면 둘 다에 짧게 답한다.\n\n"
            f"{tagged}"
        )


RECENT_POOL_THREAD_PREFIX = "recent-roots"
_RECENT_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix=RECENT_POOL_THREAD_PREFIX)


def recent_for_turn_later(
    transcript: Any, ctx: Any, config: Any, owner_ids: frozenset[str], skip: bool,
) -> Callable[[], str]:
    """Starts recent_for_turn beside the caller's own Slack reads; call the result for the block.

    A skipped turn reads nothing, so no thread is used for it.
    """
    if skip:
        return lambda: ""
    future = _RECENT_POOL.submit(recent_for_turn, transcript, ctx, config, owner_ids, skip)
    return future.result


def recent_for_turn(transcript: Any, ctx: Any, config: Any, owner_ids: frozenset[str], skip: bool) -> str:
    """The block for one turn; skip or any failure gives "" so the turn goes on.

    A light_context channel gives non-owner turns the smaller budget.
    """
    if skip:
        return ""
    light = bool(config and config.light_context and ctx.user not in owner_ids)
    try:
        return str(transcript.recent_roots(ctx.channel, ctx.ts, frozenset({ctx.thread_ts}), light=light))
    except Exception:
        log.warning("channel_recent_context 구성 실패", exc_info=True)
        return ""
