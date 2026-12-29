"""Posts replies and handles the failure paths: two rendering modes
per channel (rich markdown blocks vs. plain mrkdwn), chunk
verification with a safe fallback, falling back to plain text when
Slack rejects rich blocks, and a partial-delivery notice on failed
chunk sends.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING, Any

from slack_sdk.errors import SlackClientError

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.channel_kind import is_direct_message_channel
from slack_cli_agent.core.errors import PartialPostError, SlackError
from slack_cli_agent.core.markers import (
    ELAPSED_LINE,
    ELAPSED_MODEL_LINE,
    split_leaked_tags,
    strip_control_tags,
)
from slack_cli_agent.core.secrets import count_outbound_secrets, redact_outbound
from slack_cli_agent.observability.audit import IncidentKind
from slack_cli_agent.render import cards, table_blocks
from slack_cli_agent.render.blocks import BlockBuilder
from slack_cli_agent.render.bold import fix_bold_flanking
from slack_cli_agent.render.file_links import strip_file_permalinks
from slack_cli_agent.render.markdown import MarkdownConverter
from slack_cli_agent.render.notion_links import fix_notion_links
from slack_cli_agent.render.splitter import (
    ContentSplitter,
    CsvFilePayload,
    block_cost,
    extract_csv_blocks,
    split_by_block_budget,
)
from slack_cli_agent.render.verifier import SplitVerifier
from slack_cli_agent.slack.call_errors import SLACK_CALL_ERRORS

if TYPE_CHECKING:
    from slack_cli_agent.engine.base import Usage

log = logging.getLogger(__name__)

COLOR_FAIL = "#d64541"


def _has_block_markup(text: str) -> bool:
    """True when the body holds a heading, table, or divider -- markup Slack
    stores as its own block (header/table/divider) rather than folding into
    rich_text. Code fences are skipped: a divider or pipe shown as an example
    there is content, not markup."""
    fenced = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        if stripped.startswith("#"):
            return True
        if stripped in ("---", "***", "___"):
            return True
        if stripped.startswith("|") and stripped.endswith("|"):
            return True
    return False


@dataclass(frozen=True)
class PostReceipt:
    """Where a post landed: the thread it went under and each message's ts."""

    parent_ts: str
    message_ts: tuple[str, ...]
    # A format review rewrites the message from the stored body, and the
    # original would put the csv back inline.
    body: str = ""


@dataclass(frozen=True)
class RichPayload:
    """One chunk rendered for a rich channel.

    `body` and `note` are kept alongside the Slack arguments because the
    plain-text fallback in post() re-sends the same chunk without blocks
    and needs the two parts split_context() separated.
    """

    body: str
    note: str
    text: str
    blocks: list[dict[str, Any]] = field(default_factory=list)
    # Same chunk as plain markdown blocks, set only when tables were turned
    # into table blocks. A rejected table payload retries with these before
    # dropping to plain text.
    markdown_blocks: list[dict[str, Any]] | None = None


def _tool_counts(names: Sequence[str]) -> str:
    """`Bash 5, Read 2`: most calls first, ties in first-call order."""
    counts: dict[str, int] = {}
    for name in names:
        if name:
            counts[name] = counts.get(name, 0) + 1
    ranked = sorted(counts.items(), key=lambda item: -item[1])
    return ", ".join(f"{name} {n}" for name, n in ranked) or "없음"


class MessagePublisher:
    def __init__(
        self,
        client: Any,
        settings: RuntimeSettings,
        markdown: MarkdownConverter,
        splitter: ContentSplitter,
        verifier: SplitVerifier,
        blocks: BlockBuilder,
        bot_display_name: str,
        audit: Callable[..., None] | None = None,
        backup_dir: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = client
        self._settings = settings
        self._markdown = markdown
        self._splitter = splitter
        self._verifier = verifier
        self._blocks = blocks
        self._bot_display_name = bot_display_name
        self._audit = audit or (lambda **_: None)
        # None skips backup and verify, keeping the plain chat.update path.
        self._backup_dir = backup_dir
        self._clock = clock

    def apply_elapsed_model_line(self, body: str, model: str, rich: bool) -> str:
        """Appends the model-name footer, only for rich channels with a model set.

        Strips any existing footer first — a model sometimes echoes
        prior context and writes this same line itself, and leaving
        both would produce two lines with possibly different values.
        """
        if not rich or not model:
            return body
        cleaned = ELAPSED_MODEL_LINE.sub("", body.rstrip()).rstrip()
        return cleaned.rstrip() + f"\n> 주 실행모델 : {model}"

    def apply_elapsed_footer(self, body: str, rich: bool, *, elapsed: float | None) -> str:
        """Appends only the elapsed-time line, dropping any copy the model wrote."""
        if not rich or elapsed is None:
            return body
        cleaned = ELAPSED_LINE.sub("", body.rstrip()).rstrip()
        return cleaned + f"\n\n> 걸린 시간 : {elapsed:.0f}초"

    def apply_stats_footer(
        self, body: str, model: str, rich: bool, *, elapsed: float | None, effort: str | None, usage: Usage | None,
        subagents: Sequence[str] | None = None,
        tools_used: Sequence[str] | None = None,
        tools_blocked: Sequence[str] | None = None,
        tools_failed: Sequence[str] | None = None,
    ) -> str:
        """Stats footer: elapsed time, main model and effort, tokens, cache hit rate, subagents used.

        Lines the model imitated are removed first. subagents None (an engine that could
        not read the record, watch reports) omits the subagent line; an empty list means none.
        """
        if not rich or not model:
            return body
        cleaned = ELAPSED_MODEL_LINE.sub("", body.rstrip()).rstrip()
        cleaned = ELAPSED_LINE.sub("", cleaned).rstrip()
        out = cleaned
        if elapsed is not None:
            out += f"\n\n> 걸린 시간 : {elapsed:.0f}초"
        out += f"\n> 주 실행모델 : {model}" + (f" · {effort}" if effort else "")
        if usage is not None:
            def k(n: int) -> str:
                return f"{n / 1_000_000:.1f}M" if n >= 1_000_000 else (f"{n / 1_000:.0f}k" if n >= 1_000 else str(n))
            i, o = usage.input_tokens, usage.output_tokens
            made, read = usage.cache_creation_tokens, usage.cache_read_tokens
            side = i + made + read
            out += (f"\n> 토큰 : {i + made + read + o:,}개 (입력 {k(i)} / 캐시 기록 {k(made)} / "
                    f"캐시 읽기 {k(read)} / 출력 {k(o)})"
                    f"\n> 캐시 적중률 : {(100 * read / side if side else 0):.0f}퍼센트")
        else:
            out += "\n> 토큰 : 기록 없음"
        if subagents is not None:
            names = list(dict.fromkeys(name for name in subagents if name))
            out += f"\n> 사용한 서브에이전트 : {', '.join(names) if names else '없음'}"
        if tools_used is not None:
            out += f"\n> 사용한 도구 : {_tool_counts(tools_used)}"
            out += f"\n> 블로킹된 도구 : {_tool_counts(tools_blocked or ())}"
        if tools_failed:
            out += f"\n> 실패한 도구 : {_tool_counts(tools_failed)}"
        return out

    def _markdown_blocks(
        self, part: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        """Blocks for plain markdown: markdown blocks, tables as table blocks.
        Also returns the all-markdown form for a retry and whether any table
        was converted."""
        blocks: list[dict[str, Any]] = []
        markdown_blocks: list[dict[str, Any]] = []
        converted = False
        # A paragraph after a list gets its own markdown block, or Slack
        # glues it under the last bullet. Slack caps a message at 50
        # blocks; past a safe count keep one.
        pieces = self._blocks.split_after_lists(part)
        if len(pieces) > 20:
            pieces = [part]
        for i, piece in enumerate(pieces):
            # A split alone still renders flush under the bullet; the
            # zero-width line gives one blank line.
            if i:
                piece = self._blocks.LIST_GAP + piece
            markdown_blocks.append({"type": "markdown", "text": piece})
            table = None
            try:
                table = table_blocks.to_blocks(piece)
            except Exception:  # a conversion bug must not cost the answer
                log.exception("표 블록 변환 실패, markdown 블록으로 보낸다")
            if table:
                blocks.extend(table)
                converted = True
            else:
                blocks.append({"type": "markdown", "text": piece})
        return blocks, markdown_blocks, converted

    def _card_blocks(
        self, part: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        """Blocks for text with cards: a container per card, markdown around
        them. A card that cannot be a container is sent as flattened markdown.
        The all-markdown form is always returned for a retry."""
        blocks: list[dict[str, Any]] = []
        markdown_blocks: list[dict[str, Any]] = []
        for seg in cards.segments(part):
            text = "\n".join(seg.lines).strip("\n")
            if not text.strip():
                continue
            built = None
            if seg.kind == "card":
                try:
                    built = cards.container(seg)
                except (ValueError, KeyError, IndexError, TypeError):  # a card bug must not cost the answer
                    log.exception("카드 블록 변환 실패, markdown 블록으로 보낸다")
                text = fix_bold_flanking(cards.flatten(text))
            if built is not None:
                blocks.append(built)
                markdown_blocks.append({"type": "markdown", "text": text})
                continue
            plain, plain_md, _ = self._markdown_blocks(text)
            blocks.extend(plain)
            markdown_blocks.extend(plain_md)
        if len(blocks) > 45:
            return list(markdown_blocks), list(markdown_blocks), False
        return blocks, markdown_blocks, True

    def _rich_payload(self, part: str, *, split_note: bool) -> RichPayload:
        """Renders one chunk into Slack arguments for a rich channel."""
        note = ""
        if split_note:
            part, note = self._blocks.split_context(part)
        part = fix_bold_flanking(part)
        blocks: list[dict[str, Any]] = []
        markdown_blocks: list[dict[str, Any]] = []
        converted = False
        if part.strip() and cards.has_card(part):
            blocks, markdown_blocks, converted = self._card_blocks(part)
        elif part.strip():
            blocks, markdown_blocks, converted = self._markdown_blocks(part)
            if converted and len(blocks) > 45:
                blocks, converted = list(markdown_blocks), False
        if note:
            ctx = {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": note}],
            }
            blocks.append(ctx)
            markdown_blocks.append(ctx)
        return RichPayload(
            body=part, note=note, text=self._blocks.preview(cards.flatten(part) or note), blocks=blocks,
            markdown_blocks=markdown_blocks if converted else None,
        )

    def _audit_table_rejected(self, channel: str, thread_ts: str, exc: Exception) -> None:
        log.warning("표 블록 거절, markdown 블록으로 다시 보낸다 : %s", exc)
        self._audit(
            kind=IncidentKind.BLOCKS_REJECTED.value, channel=channel,
            thread_ts=thread_ts or "", error=str(exc), body="table_blocks",
        )

    def _post_with_table_fallback(
        self, kwargs: dict[str, Any], payload: RichPayload | None,
        channel: str, thread_ts: str,
    ) -> Any:
        """Posts; when built table blocks are rejected, retries once with the
        plain markdown blocks Slack converts itself before the caller's
        plain-text fallback takes over."""
        try:
            return self._client.chat_postMessage(**kwargs)
        except SLACK_CALL_ERRORS as exc:
            if payload is None or not payload.markdown_blocks or not self._verifier.blocks_rejected(exc):
                raise
            self._audit_table_rejected(channel, thread_ts, exc)
            kwargs["blocks"] = payload.markdown_blocks
            return self._client.chat_postMessage(**kwargs)

    def _redact(self, channel: str, thread_ts: str, text: str) -> str:
        """Masks credentials before anything is sent.

        Runs ahead of csv extraction and splitting, so the uploaded file, every
        chunk and the plain-text fallback all start from the masked body. The
        audit row carries the count only, never the value.
        """
        found = count_outbound_secrets(text)
        if not found:
            return text
        log.warning("게시 본문의 비밀값 %d 건을 가렸다 : 채널 %s", found, channel)
        self._audit(
            kind=IncidentKind.SECRET_REDACTED.value, channel=channel,
            thread_ts=thread_ts or "", count=found,
        )
        return redact_outbound(text)

    def _strip_control_tags(self, channel: str, thread_ts: str, text: str) -> str | None:
        """Drops internal markers and records them. None when nothing but
        markers was there, so an empty message is never posted."""
        cleaned, leaked = strip_control_tags(text)
        if not leaked:
            return text
        log.warning("내부 표식이 본문에 남아 있었다. 떼고 올린다 : %s", leaked)
        known, unknown = split_leaked_tags(leaked)
        if known:
            self._audit(
                kind=IncidentKind.CONTROL_TAG_LEAK.value, channel=channel,
                thread_ts=thread_ts, tags=known,
            )
        if unknown:
            self._audit(
                kind=IncidentKind.UNKNOWN_TAG.value, channel=channel,
                thread_ts=thread_ts, tags=unknown,
            )
        if not cleaned.strip():
            self._audit(
                kind=IncidentKind.EMPTY_AFTER_TAGS.value, channel=channel,
                thread_ts=thread_ts, tags=leaked,
            )
            return None
        return cleaned

    def _fix_notion_links(self, channel: str, thread_ts: str, text: str) -> str:
        text, fixed = fix_notion_links(text)
        if fixed:
            self._audit(
                kind=IncidentKind.NOTION_LINK_FIXED.value, channel=channel,
                thread_ts=thread_ts, links=fixed,
            )
        return text

    def _strip_file_links(self, channel: str, thread_ts: str, text: str) -> str:
        """Removes Slack file permalinks. Slack re-attaches a linked file
        to the message, so leaving the link posts the same file card twice.

        When the body is nothing but file links, stripping would leave it empty
        and the reply would silently vanish (post returns None, update raises).
        A duplicated card beats no answer, so the links stay in that case.
        The model footer (apply_elapsed_model_line) does not count as content:
        a rich answer of one link plus that footer would otherwise post the
        footer alone.
        """
        stripped = strip_file_permalinks(text)
        if stripped != text and not ELAPSED_MODEL_LINE.sub("", stripped).strip():
            log.info("본문이 파일 링크뿐이라 떼지 않았다 : %s", thread_ts)
            return text
        if stripped != text:
            log.info("파일 permalink 를 본문에서 뗐다. 같은 파일이 두 번 붙는다 : %s", thread_ts)
            self._audit(
                kind=IncidentKind.FILE_PERMALINK_STRIPPED.value,
                channel=channel, thread_ts=thread_ts,
            )
        return stripped

    def post(
        self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False,
        broadcast: bool = False,
    ) -> str | None:
        """Posts and returns the thread parent ts (see post_receipt)."""
        receipt = self.post_receipt(channel, thread_ts, text, rich, flat=flat, broadcast=broadcast)
        return (receipt.parent_ts or None) if receipt is not None else None

    def post_blocks(
        self, channel: str, thread_ts: str, text: str, blocks: list[dict[str, Any]],
    ) -> str | None:
        """Posts a caller-built Block Kit payload; `text` is the notification
        and search fallback. Returns the thread parent ts like `post`.

        The caller owns redaction and length limits. If Slack rejects the
        blocks, the same message goes out as plain `text` rather than being lost.
        """
        kwargs: dict[str, Any] = {"channel": channel, "text": text, "blocks": blocks}
        parent_ts = None if is_direct_message_channel(channel) else (thread_ts or None)
        if parent_ts:
            kwargs["thread_ts"] = parent_ts
        try:
            try:
                res = self._client.chat_postMessage(**kwargs)
            except SLACK_CALL_ERRORS as exc:
                if not self._verifier.blocks_rejected(exc):
                    raise
                self._audit(
                    kind=IncidentKind.BLOCKS_REJECTED.value, channel=channel,
                    thread_ts=thread_ts, error=str(exc), body=text[:2000],
                )
                res = self._client.chat_postMessage(**{k: v for k, v in kwargs.items() if k != "blocks"})
        except SLACK_CALL_ERRORS as exc:
            self._audit(
                kind=IncidentKind.POST_FAILED.value, channel=channel, thread_ts=thread_ts,
                sent=0, total=1, error=str(exc),
            )
            raise SlackError(str(exc)) from exc
        return parent_ts or str(res["ts"])

    def post_receipt(
        self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False,
        broadcast: bool = False,
    ) -> PostReceipt | None:
        """Posts using the channel's rendering mode.

        The receipt keeps the thread parent apart from the ts of each message
        actually posted. In a thread they differ: an answer's own ts is the
        first chunk's.

        Rich channels get the markdown source verbatim in a markdown
        block; everything else gets it downgraded to mrkdwn. Channels
        reply in a thread; DMs post directly, and so does a `flat` channel
        (flat_reply) that reads as a feed rather than a conversation.

        `broadcast` (broadcast_reply) keeps the thread reply and also sends its
        first message to the channel (Slack's reply_broadcast). Only the first
        chunk is broadcast, so a long answer does not repeat in the channel.
        It has no effect when the post is flat or a DM, which have no thread.

        A ```csv fenced block is always pulled out and uploaded as a file
        instead of being posted inline: a csv left in the message can't be
        downloaded and opened in a spreadsheet. The body keeps a one-line note
        where the block was; the file is attached to the same thread once the
        text has posted.

        Notion page links missing `p/` are fixed first, here rather than in
        the guard pipeline, so every caller (watch reports, review results,
        engine failure bodies) gets it.
        """
        # Last gate before any send: watch reports, reviews and notices reach
        # here without the main pipeline's marker pass, so one path forgetting
        # to strip would leak the marker.
        cleaned = self._strip_control_tags(channel, thread_ts, text)
        if cleaned is None:
            return None
        text = self._redact(channel, thread_ts, cleaned)
        text = self._fix_notion_links(channel, thread_ts, text)
        text = self._strip_file_links(channel, thread_ts, text)
        text, csv_payloads = extract_csv_blocks(text)
        if rich:
            separated = self._verifier.separate_tables(text)
            chunks = self._splitter.split_for_blocks(separated)
            problems = self._verifier.verify_chunks(separated, chunks)
            if problems:
                self._audit(
                    kind=IncidentKind.SPLIT_BROKEN.value, channel=channel, thread_ts=thread_ts,
                    problems=[p.reason for p in problems], total=len(text),
                    sizes=[len(c) for c in chunks],
                    evidence=[
                        {"reason": p.reason, "line_no": p.line_no, "excerpt": p.excerpt}
                        for p in problems
                    ],
                )
                chunks = self._verifier.safe_fallback(separated)
            # separate_tables split tables and paragraphs into distinct
            # chunks, and split_for_blocks rejoined them, losing the
            # blank line between them. Re-separate now that
            # verification is done.
            chunks = [self._verifier.separate_tables(c) for c in chunks]
        else:
            chunks = self._splitter.chunk(self._markdown.to_mrkdwn(cards.flatten(text)))

        # An empty body makes split_for_blocks() return nothing, and the send
        # loop below then does nothing at all — indistinguishable from a
        # successful post.
        if not any(chunk.strip() for chunk in chunks):
            log.warning("빈 본문이라 게시하지 않았다 : 채널 %s, 스레드 %s", channel, thread_ts or "없음")
            return None

        # Empty means "no thread yet", same as None. Leaving "" in would
        # never take the res["ts"] branch below, so the caller gets "" back
        # and later chunks post at top level instead of under the first.
        parent_ts = (
            None
            if (flat or is_direct_message_channel(channel))
            else (thread_ts or None)
        )
        sent = 0
        posted: list[str] = []
        # A rejected chunk can be replaced in place by smaller pieces, so this
        # walks a mutable list rather than the original chunks.
        pending = list(chunks)
        idx = 0
        while idx < len(pending):
            part = pending[idx]
            # # No username is passed: overriding it stores a bot_message without user, and the
            # # thread would show two identities next to posts under the bot user.
            kwargs: dict[str, Any] = {"channel": channel}
            note = ""
            if rich:
                payload = self._rich_payload(part, split_note=idx == len(pending) - 1)
                part, note = payload.body, payload.note
                kwargs["text"] = payload.text
                kwargs["blocks"] = payload.blocks
            else:
                kwargs["text"] = part
            if parent_ts:
                kwargs["thread_ts"] = parent_ts
                if broadcast and not posted:
                    kwargs["reply_broadcast"] = True

            try:
                res = self._post_with_table_fallback(kwargs, payload if rich else None,
                                                     channel, thread_ts)
            except SLACK_CALL_ERRORS as exc:
                if rich and self._verifier.block_limit_exceeded(exc):
                    pieces = self._resplit(pending[idx])
                    if len(pieces) > 1:
                        self._audit(
                            kind=IncidentKind.BLOCKS_RESPLIT.value, channel=channel,
                            thread_ts=thread_ts, pieces=len(pieces),
                            cost=block_cost(part), sizes=[len(piece) for piece in pieces],
                        )
                        pending[idx : idx + 1] = pieces
                        continue
                if rich and self._verifier.blocks_rejected(exc):
                    self._audit(
                        kind=IncidentKind.BLOCKS_REJECTED.value, channel=channel,
                        thread_ts=thread_ts, error=str(exc), body=part[:2000],
                    )
                    whole = f"{part}\n\n> {note}" if note else part
                    plain_ts: list[str] = []
                    retry_exc = self._try_plain(kwargs, whole, parent_ts, plain_ts)
                    if plain_ts:
                        posted.extend(plain_ts)
                        parent_ts = parent_ts or plain_ts[0]
                        sent += 1
                    if retry_exc is None:
                        idx += 1
                        continue
                    exc = retry_exc  # fold the retry failure into the original

                self._audit(
                    kind=IncidentKind.POST_FAILED.value, channel=channel, thread_ts=thread_ts,
                    sent=sent, total=len(pending), error=str(exc),
                )
                if sent:
                    try:
                        self._client.chat_postMessage(
                            channel=channel,
                            thread_ts=parent_ts,
                            text=f"답변이 {sent}/{len(pending)} 까지만 전달됐습니다.",
                            attachments=[{
                                "color": COLOR_FAIL,
                                "text": (
                                    f"답변이 {sent}/{len(pending)} 까지만 전달됐습니다. "
                                    "나머지는 보내지 못했습니다."
                                ),
                            }],
                        )
                    except SLACK_CALL_ERRORS as notify_exc:  # a failed notice must not block the original report
                        log.warning("부분 발송 실패 안내 전송 실패 : %s", notify_exc)
                if sent:
                    raise PartialPostError(str(exc), sent=sent) from exc
                raise SlackError(str(exc)) from exc
            sent += 1
            idx += 1
            posted.append(res["ts"])
            if parent_ts is None:
                parent_ts = res["ts"]

        if rich and len(pending) > 1:
            self._audit(
                kind=IncidentKind.SPLIT.value, channel=channel, thread_ts=thread_ts,
                total=len(text), sizes=[len(c) for c in pending],
            )
        self._upload_csv(channel, parent_ts, csv_payloads)
        return PostReceipt(parent_ts=parent_ts or "", message_ts=tuple(posted), body=text)

    def _try_plain(
        self, kwargs: dict[str, Any], whole: str, parent_ts: str | None, out: list[str]
    ) -> SlackClientError | OSError | HTTPException | None:
        """Runs `_post_plain`, returning its failure instead of raising it."""
        try:
            self._post_plain(kwargs, whole, parent_ts, out)
        except SLACK_CALL_ERRORS as exc:
            return exc
        return None

    def _post_plain(
        self, kwargs: dict[str, Any], whole: str, parent_ts: str | None, out: list[str]
    ) -> None:
        """Posts one rejected chunk as mrkdwn text, in as many messages as the
        text limit needs. Appends each posted ts to `out`, so a caller still
        sees them when a later message fails."""
        plain = {k: v for k, v in kwargs.items() if k != "blocks"}
        for text in self._splitter.chunk(self._markdown.to_mrkdwn(whole), 3900):
            plain["text"] = text
            res = self._client.chat_postMessage(**plain)
            out.append(res["ts"])
            plain.pop("reply_broadcast", None)
            if not parent_ts:
                plain["thread_ts"] = out[0]

    def _upload_csv(
        self, channel: str, parent_ts: str | None, payloads: list[CsvFilePayload]
    ) -> None:
        """Uploads each extracted ```csv block as a file under the posted
        message.

        A failed upload is not swallowed: the body already says "uploaded as a
        file", so a missing file would read as content that silently vanished.
        It's recorded, and the raw csv is posted back inline as a fenced block
        so the data survives even when the upload API is down.
        """
        failed: list[CsvFilePayload] = []
        for payload in payloads:
            kwargs: dict[str, Any] = {
                "channel": channel,
                "filename": payload.filename,
                "title": payload.filename,
                "content": payload.content,
            }
            if parent_ts:
                kwargs["thread_ts"] = parent_ts
            try:
                self._client.files_upload_v2(**kwargs)
            except SLACK_CALL_ERRORS as exc:  # a failed upload must fall back to inline, not lose the data
                log.warning("CSV 파일을 올리지 못했다 : %s : %s", payload.filename, exc)
                self._audit(
                    kind=IncidentKind.CSV_UPLOAD_FAILED.value, channel=channel,
                    thread_ts=parent_ts or "", filename=payload.filename, error=str(exc),
                )
                failed.append(payload)
        if not failed:
            return
        sent = 0
        for payload in failed:
            recovered = payload.content.decode("utf-8-sig", errors="replace")
            header = f"{payload.filename} (파일 업로드 실패, 본문으로 대신 올립니다):\n"
            for piece in self._fence_pieces(header, recovered):
                try:
                    self._client.chat_postMessage(
                        channel=channel,
                        text=piece,
                        **({"thread_ts": parent_ts} if parent_ts else {}),
                    )
                except SLACK_CALL_ERRORS as repost_exc:  # a missing tail must be reported, not hidden
                    log.warning("CSV 본문 대체 게시도 실패 : %s", repost_exc)
                    raise PartialPostError(
                        f"CSV 대체 게시가 중간에 실패했다 : {payload.filename}", sent=sent
                    ) from repost_exc
                sent += 1

    @staticmethod
    def _fence_pieces(header: str, content: str, limit: int = 3900) -> list[str]:
        """Splits csv text on line boundaries into fenced messages that each
        fit `limit`; joining the fenced bodies restores `content`."""
        room = limit - len(header) - 8
        lines: list[str] = []
        for line in content.splitlines(keepends=True):
            while len(line) > room:
                lines.append(line[:room])
                line = line[room:]
            lines.append(line)
        pieces: list[str] = []
        cur = ""
        for line in lines:
            if cur and len(cur) + len(line) > room:
                pieces.append(cur)
                cur = ""
            cur += line
        pieces.append(cur)
        if not cur:
            pieces = [""]
        return [
            f"{header if i == 0 else ''}```\n{body}```"
            for i, body in enumerate(pieces)
        ]

    @staticmethod
    def _resplit(part: str) -> list[str]:
        """Halves one chunk's block budget. Slack counted more blocks than the
        local estimate did, so the next try aims well under what it just was."""
        return split_by_block_budget(part, max(1, block_cost(part) // 2))

    def delete(self, channel: str, ts: str) -> None:
        """Deletes one of this bot's own messages (an ack left without its question)."""
        self._client.chat_delete(channel=channel, ts=ts)

    def update(self, channel: str, ts: str, text: str, rich: bool) -> list[str]:
        """Rewrites one already-posted message, using the channel's mode.

        Rewrites only — it never posts. chat.update touches a single ts, so a
        correction that no longer fits in one message is refused rather than
        sent as its first chunk with the rest dropped. Returns the block types
        Slack was given, so the caller can report what the message became
        ([] for a plain-text channel).
        """
        cleaned = self._strip_control_tags(channel, ts, text)
        if cleaned is None:
            raise SlackError("교정본에 내부 표식만 있어 갱신하지 않았다")
        text = self._redact(channel, ts, cleaned)
        # So a correction can't post a dead link or re-attach a file.
        text = self._fix_notion_links(channel, ts, text)
        text = self._strip_file_links(channel, ts, text)
        if rich:
            body = self._verifier.separate_tables(text)
            chunks = self._splitter.split_for_blocks(body)
        else:
            chunks = self._splitter.chunk(self._markdown.to_mrkdwn(cards.flatten(text)))
        if not any(chunk.strip() for chunk in chunks):
            raise SlackError("교정본이 비어 있어 갱신하지 않았다")
        if len(chunks) > 1:
            raise SlackError(
                f"교정본이 한 메시지에 들어가지 않는다 : {len(chunks)} 조각, {len(text)}자. "
                "메시지 하나만 고칠 수 있으므로 갱신하지 않았다"
            )

        kwargs: dict[str, Any] = {"channel": channel, "ts": ts}
        body, note = chunks[0], ""
        if rich:
            payload = self._rich_payload(
                self._verifier.separate_tables(chunks[0]), split_note=True
            )
            body, note = payload.body, payload.note
            kwargs["text"] = payload.text
            kwargs["blocks"] = payload.blocks
        else:
            kwargs["text"] = chunks[0]

        # A fetch failure aborts the edit rather than overwriting blind.
        self._backup_original(channel, ts)

        try:
            if rich and payload.markdown_blocks:
                try:
                    self._client.chat_update(**kwargs)
                except SLACK_CALL_ERRORS as table_exc:
                    if not self._verifier.blocks_rejected(table_exc):
                        raise
                    self._audit_table_rejected(channel, ts, table_exc)
                    kwargs["blocks"] = payload.markdown_blocks
                    self._client.chat_update(**kwargs)
            else:
                self._client.chat_update(**kwargs)
        except SLACK_CALL_ERRORS as exc:
            # chat.update touches one ts, so a rejected block payload can't be
            # split the way post() does it. Dropping the blocks is the only
            # retry left.
            if rich and self._verifier.blocks_rejected(exc):
                self._audit(
                    kind=IncidentKind.BLOCKS_REJECTED.value, channel=channel,
                    thread_ts=ts, error=str(exc), body=body[:2000],
                )
                plain = {k: v for k, v in kwargs.items() if k != "blocks"}
                whole = f"{body}\n\n> {note}" if note else body
                plain["text"] = self._markdown.to_mrkdwn(whole)[:3900]
                try:
                    self._client.chat_update(**plain)
                    return []
                except SLACK_CALL_ERRORS as retry_exc:  # fold the retry failure into the original
                    exc = retry_exc
            # Recorded under the same incident kind as a failed post, so a
            # correction that never landed is visible in the audit log.
            self._audit(
                kind=IncidentKind.POST_FAILED.value, channel=channel, thread_ts=ts,
                sent=0, total=1, error=str(exc),
            )
            raise SlackError(str(exc)) from exc
        # A 200 from chat.update doesn't prove Slack rendered the markdown.
        self._verify_rewrite(channel, ts, text, rich)
        return [str(block["type"]) for block in kwargs.get("blocks", [])]

    def _fetch_message(self, channel: str, ts: str) -> dict[str, Any] | None:
        """Reads one posted message back by ts, for backup and the post-update
        check. Tries replies first -- a thread reply isn't in channel history --
        then falls back to history. Any read failure is treated as not-found."""
        try:
            res = self._client.conversations_replies(channel=channel, ts=ts, limit=1)
            msgs = [m for m in (res.get("messages") or []) if m.get("ts") == ts]
            if not msgs:
                res = self._client.conversations_history(
                    channel=channel, latest=ts, oldest=ts, inclusive=True, limit=1
                )
                msgs = res.get("messages") or []
        except SLACK_CALL_ERRORS:  # any read failure means we can't read it back
            return None
        return msgs[0] if msgs else None

    def _backup_original(self, channel: str, ts: str) -> Path | None:
        """Saves the current body to the backup dir before chat.update runs.

        The markdown block's text is the original the human wrote; without any
        markdown block the message text is used. A fetch miss aborts the edit
        (SlackError) so a rewrite never overwrites a body it couldn't save."""
        if self._backup_dir is None:
            return None
        msg = self._fetch_message(channel, ts)
        if msg is None:
            raise SlackError("수정 전 원문을 조회하지 못해 고치지 않았다")
        markdown = [
            b.get("text") for b in (msg.get("blocks") or [])
            if b.get("type") == "markdown"
        ]
        original = "\n\n".join(t for t in markdown if t) or msg.get("text") or ""
        self._backup_dir.mkdir(parents=True, exist_ok=True)
        path = self._backup_dir / f"{channel}_{ts}_{int(self._clock())}.md"
        path.write_text(original)
        return path

    def _verify_rewrite(self, channel: str, ts: str, text: str, rich: bool) -> None:
        """Re-reads the edited message and flags a conversion that didn't take:
        only rich_text came back while the body carried a heading/table/divider
        Slack renders as its own block. Logged and audited, not raised -- the
        edit already landed."""
        if self._backup_dir is None or not rich:
            return
        msg = self._fetch_message(channel, ts)
        if msg is None:
            return
        kinds = {b.get("type") for b in (msg.get("blocks") or [])}
        if kinds <= {"rich_text"} and _has_block_markup(text):
            log.warning("리치 수정이 rich_text 로만 저장됐다 : %s %s", channel, ts)
            self._audit(
                kind=IncidentKind.REWRITE_UNCONVERTED.value,
                channel=channel, thread_ts=ts, body=text[:2000],
            )
