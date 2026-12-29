"""User prompt stage of RequestPipeline: the thread history, notes and message one turn sends."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ..session.ports import SessionScope
from ..slack.transcript import CurrentMessage, recent_for_turn_later
from .session_turns import session_key

if TYPE_CHECKING:
    from ..session.manager import SessionDecision
    from .context import RequestContext
    from .pipeline_deps import PeopleLookups, PipelineCore, ProfileFacts
    from .pipeline_greeting import GreetingReplies
    from .pipeline_ports import ThreadLedgerPort

# Same name as the pipeline module so log lines keep their %(name)s.
log = logging.getLogger("slack_cli_agent.core.pipeline")


class UserPrompt:
    def __init__(
        self, core: PipelineCore, facts: ProfileFacts, people: PeopleLookups, *,
        thread_ledger: ThreadLedgerPort | None, greeting_replies: GreetingReplies,
    ) -> None:
        self._transcript = core.transcript_builder
        self._channels = core.channels
        self._owner_ids = facts.owner_ids
        self._linked_threads = people.linked_threads
        self._thread_ledger = thread_ledger
        self._greeting_replies = greeting_replies

    def build(self, ctx: RequestContext, scope: str, decision: SessionDecision) -> str:
        """The prompt text alone."""
        return self.build_read(ctx, scope, decision)[0]

    def build_read(self, ctx: RequestContext, scope: str, decision: SessionDecision) -> tuple[str, bool]:
        """The prompt and whether its history read succeeded; the caller keeps last_seen_ts on a failure."""
        skip = decision.resume or scope == SessionScope.CHANNEL
        later = recent_for_turn_later(self._transcript, ctx, self._channels.get(ctx.channel), self._owner_ids, skip)
        if decision.resume:
            read = self._transcript.read_thread(
                ctx.channel, ctx.thread_ts, ctx.ts, scope=scope, after_ts=decision.after_ts,
                # The session already holds its own replies (TranscriptBuilder.thread_transcript).
                exclude_self=True,
            )
            transcript = read.body
        else:
            read = self._transcript.read_thread(ctx.channel, ctx.thread_ts, ctx.ts, scope=scope)
            transcript = read.body
            # The history above is length-capped; the ledger keeps the early steps.
            if scope == SessionScope.THREAD and (ledger := self._ledger_prefix(ctx)):
                transcript = f"{ledger}\n\n{transcript}"
        transcript = self._greeting_replies.note_on(session_key(ctx, scope), decision.resume, transcript)
        # The body keeps Slack's <@ID> markup, as past transcript lines do;
        # who was called goes in the bracketed head (CalledNames). A body with
        # names put in makes the model copy the bare name into its reply,
        # which neither links nor notifies.
        body = ctx.text
        note = self._linked_thread_note(ctx)
        if note:
            body = f"{body}\n\n{note}"
        current = CurrentMessage(
            ts=ctx.ts, user=ctx.user,
            raw_text=str((ctx.extra or {}).get("raw_text") or ctx.text), body=body,
        )
        recent = later()
        # The head goes on inside with_history, from ts and user -- a caller
        # cannot hand over a bare body and leave the speaker unstated.
        prompt = self._transcript.with_history(transcript, current, **({"recent": recent} if recent else {}))
        return prompt, read.read_ok

    def _ledger_prefix(self, ctx: RequestContext) -> str:
        if self._thread_ledger is None:
            return ""
        try:
            return self._thread_ledger.render(ctx.channel, ctx.thread_ts)
        except Exception:
            log.warning("스레드 장부 읽기에 실패했다", exc_info=True)
            return ""

    def _linked_thread_note(self, ctx: RequestContext) -> str:
        # A lookup failure just omits this from the prompt; it must not block the reply.
        if self._linked_threads is None:
            return ""
        try:
            # The event's own unfurl attachments ride along so a link into a
            # channel the bot can't read is still recovered from the preview
            # the sharer's message already carries.
            # The last argument turns on the owner's own Slack session for a
            # link the bot cannot read. Only an owner turn gets it:
            # controller_user_ids are GENERAL and never get the owner's
            # session, and a non-owner turn would carry a private
            # conversation only the owner can see into its answer.
            as_owner = ctx.user in self._owner_ids
            return self._linked_threads(
                ctx.text, ctx.channel, ctx.unfurl_attachments, as_owner, ctx.thread_ts
            )
        except Exception as exc:  # noqa: BLE001 — a lookup failure must not block the reply, just omit this from the prompt
            log.warning("링크된 스레드를 읽지 못했다 : %s", exc)
            return ""
