"""Short-call stage of RequestPipeline: one tool-less call answers a greeting-only owner DM, or a
short owner message that needs no work (chat_call).

The engine session is neither opened nor touched. Its next turn reads the owner's message from
Slack as an unseen message, and gets the reply sent here from `GreetingReplies`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..auth.principal import Principal, TrustLevel
from ..config.channel import channel_is_rich, channel_slug, reply_is_flat
from ..engine.base import EngineRequest, EngineResponse
from ..engine.tool_selection import ToolSelection
from ..engine.turn_cancel import turn_stopped
from ..guard.short_call import is_call_only
from ..observability.stage_marks import StageMarks
from ..session.awaiting import ChannelAwaitingPort
from ..session.manager import SessionDecision
from ..session.ports import SessionKey, SessionScope
from ..slack.transcript import CurrentMessage
from .auto_resume import is_synthetic_request, take_resume_signal
from .channel_kind import is_direct_message_channel
from .chat_call import CHAT, HISTORY_CHARS, is_chat_message
from .context import RequestContext, is_continuation
from .greeting import GREETING, CallProfile, GreetingCall, prewarm_audit_fields
from .ports import HandleOutcome
from .session_turns import scope_for, session_key
from .turn_decisions import is_owner_dm_turn
from .turn_state import _Draft, _Turn

if TYPE_CHECKING:
    from ..session.awaiting import AwaitingPort
    from .pipeline_deps import PipelineCore, Seams
    from .pipeline_finish import FinishOutcomes
    from .pipeline_publish import PublishStage
    from .pipeline_record import TurnRecorder
    from .pipeline_reply import ReplyStage
    from .turn_basis import TurnBasis, TurnBasisResolver

FAST_PATH = "greeting"
CHAT_PATH = "chat"
DEFAULT_MODE = "default"


def is_greeting_message(ctx: RequestContext) -> bool:
    """A person's DM whose whole text is one listed greeting, with nothing attached."""
    return (
        is_direct_message_channel(ctx.channel) and not ctx.from_bot
        and not (ctx.files or ctx.missed_files or ctx.unfurl_attachments)
        and not is_synthetic_request(ctx) and not is_continuation(ctx)
        and "<" not in ctx.text and is_call_only(ctx.text, ())
    )


class GreetingReplies:
    """Replies sent outside the engine session, until its next turn reads them."""

    def __init__(self) -> None:
        self._replies: dict[SessionKey, list[str]] = {}

    def add(self, key: SessionKey, body: str) -> None:
        self._replies.setdefault(key, []).append(body)

    def note_on(self, key: SessionKey, resumed: bool, transcript: str) -> str:
        """A resumed session is not shown the bot's own messages, and it never saw these replies."""
        replies = self._replies.pop(key, [])
        if not resumed or not replies:
            return transcript
        note = "[위 말 가운데 짧은 말에 이 봇이 이미 보낸 답]\n" + "\n".join(replies)
        return f"{transcript}\n\n{note}" if transcript else note


@dataclass(frozen=True, kw_only=True)
class GreetingShared:
    basis: TurnBasisResolver
    outcomes: FinishOutcomes
    reply: ReplyStage
    publisher: PublishStage
    recorder: TurnRecorder
    replies: GreetingReplies
    awaiting: AwaitingPort | None
    #: settings.chat_fast_path; None leaves chat messages to the usual path.
    chat: Callable[[str], EngineResponse] | None = None


class GreetingStage:
    def __init__(
        self, core: PipelineCore, greeting: Callable[[str], EngineResponse] | None, default_workdir: Path,
        seams: Seams, shared: GreetingShared,
    ) -> None:
        self._audit = core.audit
        self._sessions = core.session_manager
        self._greeting = greeting
        self._chat = shared.chat
        self._transcript = core.transcript_builder
        self._default_workdir = default_workdir
        self._awaiting = shared.awaiting
        self._new_request_id = seams.new_request_id
        self._new_run_id = seams.new_run_id
        self._now = seams.now
        self._monotonic = seams.monotonic
        self._basis = shared.basis
        self._outcomes = shared.outcomes
        self._reply = shared.reply
        self._publish = shared.publisher
        self._recorder = shared.recorder
        self._replies = shared.replies

    def open(self) -> None:
        """Keeps a process of each call waiting; called by the long-running worker only."""
        for call in (self._greeting, self._chat):
            if isinstance(call, GreetingCall):
                call.open()

    def close(self) -> None:
        for call in (self._greeting, self._chat):
            if isinstance(call, GreetingCall):
                call.close()

    def greet(self, ctx: RequestContext) -> HandleOutcome | None:
        """The outcome of a message answered here, or None for the usual path. Nothing is posted before a None."""
        path, call, profile = self._call_for(ctx)
        if call is None:
            return None
        start, mono_start = self._now(), self._monotonic()
        stages = self._recorder.stage_marks(mono_start)
        basis = self._basis.resolve(ctx)
        key = session_key(ctx, scope_for(ctx.channel, basis.config))
        if not self._may_answer(path, ctx, basis) or self._owes_decision(ctx, key):
            return None
        prompt = ctx.text if path == FAST_PATH else self._chat_prompt(ctx, key.scope)
        if not prompt:
            return None
        stages.mark("turn_basis")
        turn = self._greeting_turn(ctx, basis, key, (start, mono_start, stages), profile)
        turn.engine_start = self._recorder.stamp()
        turn.response = call(prompt)
        turn.engine_end = self._recorder.stamp()
        turn.calls = [turn.response]
        stages.mark("engine")
        turn.elapsed = self._now() - start
        turn.mono_elapsed = self._monotonic() - mono_start
        turn.timing = self._recorder.time_breakdown(turn)
        call_ms = round(turn.response.elapsed * 1000)
        prewarm = prewarm_audit_fields(turn.response)
        turn.fast_path = {"fast_path": path, "fast_path_call_ms": call_ms, **prewarm}
        if turn_stopped():
            return self._outcomes.stopped(turn)
        draft = self._greeting_draft(turn) if turn.response.ok else None
        if draft is None:
            self._audit.record(
                f"{path}_fallback", channel=ctx.channel, thread_ts=ctx.thread_ts, message_ts=ctx.ts,
                reason=turn.response.failure_reason or "no_recipient", call_ms=call_ms, **prewarm,
            )
            return None
        outcome = self._publish.publish(turn, draft)
        if outcome.posted_ts:
            self._replies.add(key, draft.body)
        return outcome

    def _call_for(
        self, ctx: RequestContext,
    ) -> tuple[str, Callable[[str], EngineResponse] | None, CallProfile]:
        if is_greeting_message(ctx):
            return FAST_PATH, self._greeting, GREETING
        return CHAT_PATH, self._chat if is_chat_message(ctx) else None, CHAT

    @staticmethod
    def _may_answer(path: str, ctx: RequestContext, basis: TurnBasis) -> bool:
        if path == FAST_PATH:
            return is_owner_dm_turn(basis.principal, ctx.channel)
        mode = basis.config.mode if basis.config else DEFAULT_MODE
        return basis.principal.trust is TrustLevel.OWNER and not basis.principal.delegated and mode == DEFAULT_MODE

    def _chat_prompt(self, ctx: RequestContext, scope: str) -> str:
        """The recent conversation and the message; "" when a reply's own thread could not be read."""
        history = self._transcript.thread_transcript(ctx.channel, ctx.thread_ts, ctx.ts, scope=scope)
        if not history and (scope == SessionScope.CHANNEL or ctx.thread_ts != ctx.ts):
            return ""
        raw = str((ctx.extra or {}).get("raw_text") or ctx.text)
        current = CurrentMessage(ts=ctx.ts, user=ctx.user, raw_text=raw, body=ctx.text)
        return self._transcript.with_history(history[-HISTORY_CHARS:], current)

    def _owes_decision(self, ctx: RequestContext, key: SessionKey) -> bool:
        """Whether the bot's last turn in this DM ended on a question.

        A DM message is its own thread, so the mark sits on an earlier message's thread.
        """
        if self._awaiting is None:
            return False
        if not is_direct_message_channel(ctx.channel):
            return self._awaiting.is_awaiting(ctx.channel, ctx.thread_ts)
        if not isinstance(self._awaiting, ChannelAwaitingPort):
            return True
        return self._awaiting.asked_since(ctx.channel, self._sessions.last_turn_at(key))

    def _greeting_turn(
        self, ctx: RequestContext, basis: TurnBasis, key: SessionKey, clock: tuple[float, float, StageMarks],
        profile: CallProfile,
    ) -> _Turn:
        principal: Principal = basis.principal
        config = basis.config
        start, mono_start, stages = clock
        workdir = ((config.workdir if config else None) or self._default_workdir).resolve()
        tools = ToolSelection.forbid_all()
        return _Turn(
            ctx=ctx, start=start, mono_start=mono_start, stages=stages, principal=principal,
            model=profile.model, effort=profile.effort, config=config, workdir=workdir, rich=channel_is_rich(config),
            flat=reply_is_flat(config, ctx.ts, ctx.thread_ts), broadcast=bool(config and config.broadcast_reply),
            channel_mode=config.mode if config else "default", channel_slug=channel_slug(ctx.channel, config),
            chat_level=config.chat if config else "normal", scope=key.scope, tier=basis.tier, tools=tools,
            delegation=False, key=key, fingerprint="",
            decision=SessionDecision(session_id="", resume=False, rebuild_full=False, after_ts=None),
            run_id=self._new_run_id(), mcp_selection=None, progress_log=None,
            request=EngineRequest(
                prompt=ctx.text, system_prompt="", session_id=None, resume=False,
                model=profile.model, effort=profile.effort,
                workdir=workdir, tools=tools, trust_level=principal.trust, request_id=self._new_request_id(),
                turn_tier=basis.tier,
            ),
            reach=(False, ()), context_reset=False, context_reset_reason="",
        )

    def _greeting_draft(self, turn: _Turn) -> _Draft | None:
        """The call has no control tags to give, so the recipient is the asker by construction."""
        body, blocked, recipient = self._reply.resolve_recipient(f"{turn.response.body}\n[[RECIPIENT:ASKER]]", turn.ctx)
        if blocked or not body.strip():
            return None
        return _Draft(
            body=body, watch_desc="", watch_due_raw=None, closing=False, had_nowatch=True,
            recipient=recipient, resume=take_resume_signal("")[1],
        )
