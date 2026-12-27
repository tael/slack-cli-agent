# Audit records go to both the DB (`audit` table) and an `audit.jsonl` file.
# External tools and dashboards read the jsonl, so field names there must
# stay stable; the DB is for querying and aggregation.

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..core.jsonsafe import dump_json
from ..storage.database import Database
from ..storage.repository import SqliteRepository


class IncidentKind(StrEnum):
    """Every kind string written to the `audit` table's `kind` column.

    Single source for these strings — pipeline.py, publisher.py, and
    metrics.py all read from here instead of repeating the literal, so a
    rename can't leave one caller writing a kind nothing reads back.
    """

    REQUEST = "request"
    #: What the request required of the engine and what that engine actually
    #: enforces.
    CAPABILITY = "capability"
    #: How many bytes one engine call put on the wire, and how the
    #: instructions travelled. Sizes and kinds only, never the text.
    PAYLOAD = "payload"
    #: One engine call made by a review task; its elapsed value is what
    #: timeout decisions are read from.
    REVIEW = "review"
    #: A review posted although its content check still failed after the one
    #: rewrite. `problems` lists what the check found.
    REVIEW_CHECK_FAILED = "review_check_failed"
    #: One round of the watch queue touching one job: checks/last_run only
    #: hold current state, so without this there is no record that a watch
    #: ever ran.
    WATCH_CHECKED = "watch_checked"
    #: A watch that reported and left the queue.
    WATCH_FINISHED = "watch_finished"
    #: The spend of an engine call whose outcome has no row of its own: the
    #: watch's tool-less "already reported" and "superseded" verdicts. Carries
    #: `purpose`, the engine, and the usage fields so the per-model rollup
    #: counts it.
    ENGINE_SPEND = "engine_spend"
    #: The cost table of an interactive turn whose cost-state row was not in the
    #: transcript when the request row was written. Written once the background
    #: exit ends; `found` says whether the row came by then. The per-model rollup
    #: merges it into the request row it names (session_id + prompt_id).
    COST_BACKFILL = "model_cost_backfill"
    #: A watch dropped on the age limit without its work ever finishing.
    WATCH_ABANDONED = "watch_abandoned"
    #: A tool name the progress label table has no entry for, so the step
    #: line fell back to the default wording. Recorded once per name per
    #: process.
    PROGRESS_UNKNOWN_TOOL = "progress_unknown_tool"
    SPLIT = "split"
    BLOCKS_RESPLIT = "blocks_resplit"
    SPLIT_BROKEN = "split_broken"
    BLOCKS_REJECTED = "blocks_rejected"
    POST_FAILED = "post_failed"
    #: A ```csv block was extracted for upload but files_upload_v2 failed.
    #: The raw csv is re-posted inline so the data isn't lost.
    CSV_UPLOAD_FAILED = "csv_upload_failed"
    #: A Slack file permalink was removed from an outgoing body. Slack
    #: re-attaches any linked file to the message, so the link would post the
    #: same file card twice.
    FILE_PERMALINK_STRIPPED = "file_permalink_stripped"
    LATE_ADDENDUM = "late_addendum"
    WRONG_ADDRESSEE = "wrong_addressee"
    REWRITE_LOSS = "rewrite_loss"
    FIGURATIVE_FIX = "figurative_fix"
    #: A rich chat.update came back stored as rich_text only, while the body
    #: carried a heading/table/divider that Slack renders as its own block. A
    #: 200 from chat.update doesn't prove the markdown took.
    REWRITE_UNCONVERTED = "rewrite_unconverted"
    SILENT = "silent"
    #: A reply arrived without a `[[RECIPIENT:...]]` tag while recipient
    #: enforcement was on. The body is held while the tag alone is re-asked.
    MISSING_RECIPIENT = "missing_recipient"
    #: How the tool-less re-ask for a missing tag went: `recovered` False
    #: means the turn ended silent with neither the body nor a notice posted.
    MISSING_RECIPIENT_RETRY = "missing_recipient_retry"
    #: An undeclared `[[...]]` marker line dropped before publish. Logged
    #: rather than silently eaten so an invented marker surfaces.
    UNKNOWN_TAG = "unknown_tag"
    #: A declared marker line still in the body at publish time, so its own
    #: handler missed it; dropped and logged.
    CONTROL_TAG_LEAK = "control_tag_leak"
    #: Nothing but markers was left once they were dropped, so nothing was
    #: posted.
    EMPTY_AFTER_TAGS = "empty_after_tags"
    #: One published reply's watch disposition, as a `verdict` field:
    #: "watch" (a follow-up watch was registered), "nowatch" (the model
    #: ended with `[[NOWATCH]]` to say none was needed), or "missing"
    #: (neither — it left the call ambiguous).
    WATCH_VERDICT = "watch_verdict"
    #: The question message was gone from its thread at publish time, so the
    #: reply was withheld rather than dropped onto whatever thread now holds
    #: those coordinates.
    ORIGIN_DELETED = "origin_deleted"
    #: An owner turn posted a reply addressed to a bot, and its message ts
    #: went into the delegation ledger. `to` is the bot, `posted` the message
    #: ts written.
    DELEGATION_RECORDED = "delegation_recorded"
    #: The engine had already posted a file in the thread through a tool, so
    #: the final answer was written over that message instead of posted as a
    #: second reply. `target_ts` is the file message that now holds the answer.
    TOOL_POST_MERGED = "tool_post_merged"
    #: Rewriting the tool's file message failed; the answer was posted as a
    #: separate reply instead.
    TOOL_POST_MERGE_FAILED = "tool_post_merge_failed"
    #: Someone other than the owner mentioned or invited the bot in an
    #: unregistered channel. `user` is who, `notified` whether the owner was
    #: called this time or the cooldown held it.
    UNREGISTERED_MENTION = "unregistered_mention"
    UNREGISTERED_INVITE = "unregistered_invite"
    #: Credential-shaped strings were masked out of a reply before it was
    #: posted. The value itself is never kept.
    SECRET_REDACTED = "secret_redacted"
    #: The turn rendered a Mermaid PNG without posting it, so it was rerun
    #: once in the same session to post. `rerun` is False on a
    #: fallback-engine turn, which cannot resume the session.
    RENDER_WITHOUT_POST = "render_without_post"
    #: The answer says a task was handed to another bot, and the turn posted
    #: nothing to Slack. Log only.
    HANDOFF_CLAIM_UNBACKED = "handoff_claim_unbacked"
    #: A codex turn made pictures and called no posting tool, so the code
    #: uploaded them to the thread. `files` names them; the _FAILED kind
    #: carries `error` instead.
    GENERATED_IMAGE_AUTOPOST = "generated_image_autopost"
    GENERATED_IMAGE_AUTOPOST_FAILED = "generated_image_autopost_failed"
    #: Files an isolated engine queued and the bot posted for it (slack/upload_outbox.py).
    QUEUED_UPLOAD_POSTED = "queued_upload_posted"
    QUEUED_UPLOAD_FAILED = "queued_upload_failed"
    #: A registered `"join": true` channel the bot joined at start; the
    #: _FAILED kind carries `error`.
    CHANNEL_JOIN = "channel_join"
    CHANNEL_JOIN_FAILED = "channel_join_failed"

    #: A non-owner DM answered by the isolated read-only turn. `question` and
    #: `reply` hold both texts, `dm_kind` the model's class, `fallback`
    #: whether the fixed notice went out instead.
    DM_REPLY = "dm_reply"
    #: A DM past the person's daily cap: recorded, not answered.
    DM_REPLY_CAPPED = "dm_reply_capped"
    DM_REPLY_FAILED = "dm_reply_failed"
    #: A DM the word rule took for probing the bot's setup. `count_today`
    #: is that person's count for the day.
    DM_PROBE = "dm_probe"
    #: One daily DM report run: `day`, `rows`, `ok`.
    DM_REPORT = "dm_report"
    #: A colleague's DM that went unanswered because `dm_reply` is off.
    #: `user` and `question` are kept so the daily report can show the
    #: attempt.
    DM_ATTEMPT = "dm_attempt"

    #: Plain-text `@name` mentions turned into real ones. `names` lists who.
    PLAIN_MENTION = "plain_mention"
    #: A reply promised a follow-up without a `[[WATCH:]]` tag and was sent
    #: back for one rewrite.
    PROMISE_WITHOUT_WATCH = "promise_without_watch"
    #: The rewrite still promised, or never came back: the promise was cut
    #: and the fixed line appended.
    PROMISE_WITHOUT_WATCH_RETRY_FAILED = "promise_without_watch_retry_failed"
    #: The posted reply waits on the asker's decision. `by` is "tag" or
    #: "pattern".
    AWAITING_REPLY = "awaiting_reply"
    #: A reply opening with the closing marker also carried a WATCH or ASK tag; the tags
    #: were dropped. `watch` and `ask` say which.
    CLOSING_TAG_CONFLICT = "closing_tag_conflict"
    #: A closing-marker reply was posted and the thread's pending watches and awaiting
    #: state were released. `watches` is how many watches were closed.
    THREAD_CLOSED = "thread_closed"
    PEER_TURN_LIMIT = "peer_turn_limit"
    #: An unaddressed message in a joined thread left to the peer bot a human
    #: was talking to.
    PEER_SKIPPED = "peer_skipped"
    #: An unaddressed message in a joined thread the gate judged not worth an
    #: answer.
    GATE_SKIPPED = "gate_skipped"
    #: An unaddressed message the channel's `reply_ratio` left unanswered.
    RATIO_SKIPPED = "ratio_skipped"
    #: Notion `p/` links rewritten before posting.
    NOTION_LINK_FIXED = "notion_link_fixed"
    #: A review posted without its summary/detail split marker even after the
    #: retry, so it went up whole. `review_kind` says which.
    REVIEW_FORMAT = "review_format"
    WELCOME_POSTED = "welcome_posted"
    WELCOME_FAILED = "welcome_failed"
    #: A decision about re-queuing a turn's leftover work: `decision` is
    #: queued, skipped or shadow, `trigger` what asked for it.
    AUTO_RESUME = "auto_resume"
    SHADOW_ANSWERED = "shadow_answered"
    SHADOW_JUDGED = "shadow_judged"

    def __str__(self) -> str:
        return self.value


REQUEST_KIND = IncidentKind.REQUEST.value
PAYLOAD_KIND = IncidentKind.PAYLOAD.value
REVIEW_KIND = IncidentKind.REVIEW.value
REVIEW_CHECK_FAILED_KIND = IncidentKind.REVIEW_CHECK_FAILED.value
REVIEW_FORMAT_KIND = IncidentKind.REVIEW_FORMAT.value
WATCH_CHECKED_KIND = IncidentKind.WATCH_CHECKED.value
WATCH_FINISHED_KIND = IncidentKind.WATCH_FINISHED.value
WATCH_ABANDONED_KIND = IncidentKind.WATCH_ABANDONED.value
ENGINE_SPEND_KIND = IncidentKind.ENGINE_SPEND.value
COST_BACKFILL_KIND = IncidentKind.COST_BACKFILL.value

BASELINE_KINDS: tuple[IncidentKind, ...] = (
    IncidentKind.REQUEST,
    IncidentKind.CAPABILITY,
    IncidentKind.PAYLOAD,
    IncidentKind.REVIEW,
    IncidentKind.WATCH_CHECKED,
    IncidentKind.WATCH_FINISHED,
    IncidentKind.ENGINE_SPEND,
    IncidentKind.COST_BACKFILL,
    # One row per published reply, not a fault — counting it among incidents
    # would swamp the real ones.
    IncidentKind.WATCH_VERDICT,
    # A refused attempt the bot answered by calling the owner, not a fault.
    IncidentKind.UNREGISTERED_MENTION,
    IncidentKind.UNREGISTERED_INVITE,
    IncidentKind.CHANNEL_JOIN,
    # A probe or a cap is the person's doing, not a fault of the bot.
    IncidentKind.DM_REPLY,
    IncidentKind.DM_REPLY_CAPPED,
    IncidentKind.DM_PROBE,
    IncidentKind.DM_REPORT,
    IncidentKind.DM_ATTEMPT,
    IncidentKind.AWAITING_REPLY,
    IncidentKind.PEER_SKIPPED,
    IncidentKind.GATE_SKIPPED,
    IncidentKind.RATIO_SKIPPED,
    IncidentKind.WELCOME_POSTED,
    IncidentKind.SHADOW_ANSWERED,
    IncidentKind.SHADOW_JUDGED,
    IncidentKind.AUTO_RESUME,
)
#: A kind that is baseline here must not be tallied as an incident in
#: metrics.py.
BASELINE_KIND_VALUES: frozenset[str] = frozenset(k.value for k in BASELINE_KINDS)
INCIDENT_KINDS: tuple[IncidentKind, ...] = tuple(k for k in IncidentKind if k not in BASELINE_KINDS)

# Every row `record()` writes always carries a kind (see `line` below), so
# this only guards a hand-edited or otherwise corrupted row.
_DEFAULT_KIND_FOR_MISSING = IncidentKind.REQUEST.value


def normalize_kind(kind: str | None) -> str:
    return kind or _DEFAULT_KIND_FOR_MISSING


class AuditLog(SqliteRepository):
    def __init__(
        self,
        db: Database,
        jsonl_path: Path,
        now: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(db)
        self._jsonl_path = jsonl_path
        self._now = now

    def record(
        self,
        kind: str,
        *,
        channel: str = "",
        thread_ts: str = "",
        **fields: Any,
    ) -> None:
        at = self._now()
        self._execute(
            "INSERT INTO audit (at, kind, channel, thread_ts, payload) "
            "VALUES (?, ?, ?, ?, ?)",
            (at, str(kind), channel, thread_ts, dump_json(fields)),
        )
        line = {"kind": str(kind), "channel": channel, "thread_ts": thread_ts, "at": at}
        line.update(fields)
        self._append_jsonl(line)

    def record_request(
        self,
        *,
        channel: str,
        thread_ts: str,
        message_ts: str,
        session_id: str,
        resumed: bool,
        model: str,
        effort: str,
        elapsed: float,
        ok: bool,
        first_reaction_sec: float | None = None,
        queue_wait_sec: float | None = None,
        usage: Mapping[str, Any] | None = None,
        user: str = "",
        # None means the engine didn't report a turn count (e.g. Codex) —
        # distinct from 0 turns, which is a real value.
        turns: int | None = None,
        **extra: Any,
    ) -> None:
        self.record(
            REQUEST_KIND,
            channel=channel,
            thread_ts=thread_ts,
            message_ts=message_ts,
            session_id=session_id,
            resumed=resumed,
            model=model,
            effort=effort,
            elapsed=elapsed,
            ok=ok,
            first_reaction_sec=first_reaction_sec,
            queue_wait_sec=queue_wait_sec,
            usage=dict(usage) if usage is not None else None,
            user=user,
            turns=turns,
            **extra,
        )

    def rows_between(self, start: float, end: float, prefix: str) -> list[dict[str, Any]]:
        """Rows whose kind starts with `prefix` in [start, end), oldest
        first, payload fields merged in."""
        rows = self._fetch_all(
            "SELECT at, kind, channel, payload FROM audit"
            " WHERE at >= ? AND at < ? AND kind LIKE ? ORDER BY id",
            (start, end, prefix.replace("%", "") + "%"),
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            # LIKE reads "_" as any one character; the prefix is literal.
            if not str(row["kind"]).startswith(prefix):
                continue
            try:
                payload = json.loads(row["payload"])
            except (json.JSONDecodeError, TypeError):
                payload = {}
            record = dict(payload) if isinstance(payload, dict) else {}
            record.update(kind=row["kind"], channel=row["channel"], at=row["at"])
            out.append(record)
        return out

    def _append_jsonl(self, line: Mapping[str, Any]) -> None:
        self._jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._jsonl_path, "a", encoding="utf-8") as f:
            f.write(dump_json(line) + "\n")
