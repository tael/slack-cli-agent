"""Handles a request end to end: session resolution, prompt assembly, engine
call, guard corrections, and posting to Slack. Implements
``core.ports.RequestHandler`` so the worker only needs to know ``HandleOutcome``.
"""

from __future__ import annotations

import contextvars
import logging
import threading
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any, TypeVar

from ..auth.execution_policy import ExecutionPolicy
from ..auth.principal import TrustLevel
from ..config.channel import (
    ChannelConfig,
    channel_is_rich,
    reply_is_flat,
)
from ..config.channel import channel_slug as slug_for
from ..engine.base import (
    CONTEXT_RESET_RAW_KEY,
    MODEL_USAGE_KEY,
    MODEL_USAGE_SESSION_KEY,
    NO_DETAIL,
    TRUNCATED_RAW_KEY,
    EngineRequest,
    EngineResponse,
    FailureDetail,
    model_usage_audit,
)
from ..engine.tool_selection import ToolSelection
from ..engine.turn_cancel import turn_stopped
from ..guard.base import GuardContext
from ..observability.audit import IncidentKind
from ..observability.e2e_timing import e2e_audit, pickup_wait_sec
from ..observability.request_timing import RequestTiming, with_engine_tail
from ..observability.stage_marks import StageMarks
from ..prompt.sections import (
    is_silent,
    silent_reason,
)
from ..routing.workflow_router import ThreadContext, route
from ..session.manager import (
    SYSTEM_PROMPT_RESET_REASON,
    THRESHOLD_RESET_REASON,
    SessionDecision,
)
from ..slack.transcribe import transcribe_files
from .audit_execution_path import engine_tail_sec, execution_audit_fields
from .auto_resume import AutoResume, take_resume_signal
from .auto_resume import audit_fields as auto_resume_audit_fields
from .context import RequestContext
from .errors import PartialPostError
from .failure_notice import failure_notice
from .handoff_claim import find_handoff_claim, handoff_claim_unbacked
from .markers import is_closing_reply, take_nowatch_tag, take_recipient_tag
from .mcp_routing import encode_servers, select_mcp_servers
from .meta_turn import meta_turn_for
from .origin_probe import OriginCheck
from .pipeline_ack import AckShared, AckTarget, IntakeAckStage
from .pipeline_deps import (
    AckOptions,
    PeopleLookups,
    PipelineCore,
    PlanOptions,
    ProfileFacts,
    Records,
    ReplyDelivery,
    Seams,
    TurnInspection,
    TurnPolicy,
    WatchPorts,
)
from .pipeline_env import EngineEnv, EnvShared
from .pipeline_finish import FinishOutcomes, shows_failure
from .pipeline_finish_review import FinishReview
from .pipeline_flow import TurnFlow
from .pipeline_footer import TurnInspector
from .pipeline_greeting import GreetingReplies, GreetingStageMixin
from .pipeline_notes import tier_note_retarget, turn_reach, with_request_header
from .pipeline_ports import (
    AuditPort,
    ElapsedFooterPublisher,
    OpeningInstructionsEngine,
    StatsFooterPublisher,
)
from .pipeline_prompt import UserPrompt
from .pipeline_reply import (
    MENTIONED_SILENCE_NOTE,
    OWNER_TOP_LEVEL_SILENCE_NOTE,
    ReplyShared,
    ReplyStage,
    _per_call_context_tokens,
    should_rerun_mentioned_silence,
    should_rerun_owner_silence,
)
from .pipeline_retrieval import ExcerptStage
from .pipeline_slow import first_reaction_sec, queue_wait_sec, slow_request_meta
from .pipeline_warm import PrepareShared, WarmStage
from .pipeline_watch import WatchFollowUp
from .ports import HandleOutcome
from .present_people import PresentPeople
from .session_turns import SessionTurnLocks, scope_for, session_key
from .source_state import changed_since_boot
from .timeout_retry import RetryPolicy
from .turn_basis import TurnBasisResolver
from .turn_composition import CompositionShared, TurnComposition, TurnView
from .turn_contention import turn_contention_fields
from .turn_decisions import is_owner_dm_turn, session_fingerprint, turn_runs_interactive, turn_token_warning
from .turn_decisions import legacy_session_names as legacy_session_names
from .turn_model_usage import turn_model_usage as _turn_model_usage
from .turn_state import _AnswerFields, _Delivery
from .turn_state import _Draft as _Draft
from .turn_state import _Turn as _Turn

log = logging.getLogger(__name__)

# Re-exported: callers and tests import these from here.
__all__ = [
    "MENTIONED_SILENCE_NOTE",
    "OWNER_TOP_LEVEL_SILENCE_NOTE",
    "RequestPipeline",
    "should_rerun_mentioned_silence",
    "should_rerun_owner_silence",
    "tier_note_retarget",
    "turn_reach",
]

# Set per request, read by the failure path. A ContextVar, not an attribute: the
# worker handles several requests at once on one pipeline instance.
_answer_posted: contextvars.ContextVar[bool] = contextvars.ContextVar("answer_posted", default=False)


def _spawn_daemon(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name="post-correct", daemon=True).start()


class RequestPipeline(GreetingStageMixin):
    def __init__(
        self,
        *,
        core: PipelineCore,
        facts: ProfileFacts,
        people: PeopleLookups,
        delivery: ReplyDelivery,
        plan: PlanOptions,
        ack: AckOptions,
        inspect: TurnInspection,
        watch: WatchPorts,
        policy: TurnPolicy,
        records: Records,
        seams: Seams,
    ) -> None:
        self._session_turns = SessionTurnLocks()
        self._greeting, self._greeting_replies = policy.greeting, GreetingReplies()
        self._post_corrector = policy.post_corrector
        self._auto_resume = policy.auto_resume or AutoResume.disabled()
        self._retry = RetryPolicy(policy.request_timeout_sec, core.session_manager)
        self._spawn = seams.spawn or _spawn_daemon
        self._mcp_routing = policy.mcp_routing
        self._turn_token_warn = policy.turn_token_warn
        self._access = core.access_policy
        self._sessions = core.session_manager
        self._engine = core.engine
        self._invoker = core.invoker
        self._publisher = core.publisher
        self._audit = core.audit
        self._channels = core.channels
        self._default_workdir = facts.default_workdir
        self._new_run_id = seams.new_run_id
        self._new_request_id = seams.new_request_id
        self._watch_results = watch.watch_results
        self._owner_user_id = facts.owner_user_id
        # Anything that must reach the primary owner alone, such as the owner's Slack
        # session, keeps using _owner_user_id.
        self._owner_ids = facts.owner_ids
        self._name_resolver = people.name_resolver
        self._asker_is_bot = people.asker_is_bot
        self._owner_elapsed_footer = facts.owner_elapsed_footer
        self._slow_reporter = inspect.slow_reporter
        self._request_timing = inspect.request_timing
        self._turn_tools = inspect.turn_tools
        self._call_names = tuple(facts.call_names)
        self._other_bot_names = tuple(facts.other_bot_names)
        self._blocked_selfheal = inspect.blocked_selfheal
        self._command_fail_notify = inspect.command_fail_notify
        self._tool_post_merger = delivery.tool_post_merger
        self._execution_policy = policy.execution_policy or ExecutionPolicy()
        self._readable_dirs = facts.readable_dirs
        self._response_archive = records.response_archive
        self._thread_ledger = records.thread_ledger
        self._progress = records.progress
        self._stage_spans = records.stage_spans
        self._now = seams.now
        self._monotonic = seams.monotonic
        self._awaiting = delivery.awaiting
        self._transcriber = delivery.transcriber
        self._people = PresentPeople(people.participants, seams.monotonic)
        self._flow = TurnFlow(core.engine, facts, plan, delivery.awaiting)
        self._basis = TurnBasisResolver(core, policy.tool_policy, people.asker_is_bot)
        self._ack = IntakeAckStage(core, ack, AckShared(
            basis=self._basis, flow=self._flow, origin_alive=delivery.origin_alive,
            transcript_file=plan.transcript_file, now=seams.now,
        ))
        self._env = EngineEnv(
            core=core, facts=facts, policy=policy,
            shared=EnvShared(flow=self._flow, name_resolver=people.name_resolver, stage_spans=records.stage_spans),
        )
        self._origin = OriginCheck(delivery.origin_alive, seams.monotonic)
        self._reply = ReplyStage(
            core=core, facts=facts, people=people, delivery=delivery,
            shared=ReplyShared(auto_resume=self._auto_resume, origin=self._origin, mcp_routing=policy.mcp_routing),
        )
        self._composition = TurnComposition(
            core=core, facts=facts, people=people, watch=watch,
            shared=CompositionShared(present_people=self._people, ack=self._ack, reply=self._reply),
        )
        self._excerpts = ExcerptStage(policy.retrieval_config, self._composition, seams.monotonic)
        self._prompt = UserPrompt(
            core, facts, people, thread_ledger=records.thread_ledger, greeting_replies=self._greeting_replies,
        )
        self._warm = WarmStage(core, plan, PrepareShared(
            flow=self._flow, composition=self._composition, excerpts=self._excerpts, prompt=self._prompt,
        ))
        self._watch_follow_up = WatchFollowUp(core=core, delivery=delivery, watch=watch, seams=seams)
        self._inspector = TurnInspector(core.engine, inspect)
        self._finish_review = FinishReview(core, inspect.codex_review, seams.monotonic)
        # Looked up per call, so a pipeline whose _record is replaced later is still the one used.
        self._outcomes = FinishOutcomes(core.audit, self._auto_resume, lambda turn, **kw: self._record(turn, **kw))

    def handle(self, ctx: RequestContext) -> HandleOutcome:
        try:
            with self._session_turns.turn(ctx.channel, ctx.thread_ts, self._channels.get(ctx.channel)):
                return self._handle(ctx)
        except Exception as exc:
            failure = str(exc) or exc.__class__.__name__
            # With the reason string alone there is no way to tell where it
            # came from.
            log.exception("요청 처리 실패 : %s %s", ctx.channel, ctx.ts)
            self._record_best_effort(ctx, failure)
            self._post_failure_notice(ctx, exc)
            return HandleOutcome(ok=False, failure=failure, resumed=self._auto_resume.take_reservation(ctx))

    def _post_failure_notice(self, ctx: RequestContext, exc: BaseException) -> None:
        """Tells the asker the request failed, so a silent x mark is not all they get.

        Skipped once an answer is already in the thread: a notice under a
        correct answer reads as that answer having failed.
        """
        if _answer_posted.get():
            return
        try:
            notice = failure_notice(exc, ts=ctx.ts, source_changed=changed_since_boot())
            self._publisher.post(ctx.channel, ctx.thread_ts, notice, channel_is_rich(self._channels.get(ctx.channel)))
        except Exception:  # the processing failure is what this turn reports
            log.exception("실패 안내 게시 실패 : %s %s", ctx.channel, ctx.ts)

    def _report_if_slow(self, turn: _Turn) -> None:
        # A reporting failure must not flip an already-successful response to a failure.
        if self._slow_reporter is None:
            return
        try:
            self._slow_reporter.maybe_report(slow_request_meta(turn, self._channels.get(turn.ctx.channel)))
        except Exception:
            log.exception("느린 요청 보고에 실패했다")

    @property
    def audit(self) -> AuditPort:
        return self._audit

    @property
    def readable_dirs(self) -> tuple[Path, ...]:
        return self._readable_dirs

    def warm_retrieval(self) -> threading.Thread | None:
        return self._excerpts.warm()

    def ack_target(self, ctx: RequestContext) -> AckTarget | None:
        return self._ack.target(ctx)

    @staticmethod
    def _attachment_dirs(ctx: RequestContext) -> tuple[Path, ...]:
        """Scopes read access to this request's own saved files, not the
        whole attach_dir tree -- that would let one request's engine browse
        every other conversation's attachments."""
        dirs: list[Path] = []
        for f in ctx.files:
            local_path = f.get("local_path")
            if not local_path:
                continue
            parent = Path(local_path).parent
            if parent not in dirs:
                dirs.append(parent)
        return tuple(dirs)

    def _progress_session(self, turn: _Turn) -> AbstractContextManager[None]:
        """The progress display for this request, or a pass-through when it has none."""
        if self._progress is None or turn.progress_log is None:
            return nullcontext()
        return self._progress.turn_session(
            turn.ctx, turn.progress_log, lambda: shows_failure(turn),
            self._route_shadow_fields(turn.ctx, turn.decision.resume).get("route_workflow_id") or "",
        )

    def _handle(self, ctx: RequestContext) -> HandleOutcome:
        _answer_posted.set(False)
        if (skipped := self._reply.skip_absorbed(ctx)) is not None:
            return skipped
        self._people.prefetch(ctx)
        if (greeted := self._greet(ctx)) is not None:
            return greeted
        turn = self._prepare(ctx)
        try:
            self._run_engine(turn)
        finally:
            self._warm.cancel(turn.request.request_id)
        if turn_stopped():
            return self._outcomes.stopped(turn)
        if not turn.response.ok:
            return self._finish_failed(turn)
        self._settle_session(turn)
        turn.stages.mark("settle_session")
        if is_silent(turn.response.body):
            # A silent answer still owes the picture the turn made.
            self._reply.upload_generated_images(turn.ctx, turn.start, [turn.response], turn.flat)
            return self._outcomes.silent(turn, silent_reason(turn.response.body))
        draft = self._postprocess(turn)
        turn.stages.mark("postprocess")
        if draft is None:
            # No settled recipient, and a notice on a turn meant to stay quiet is
            # noise. The silent outcome still marks it done for catch-up.
            return self._outcomes.silent(turn)
        return self._publish(turn, draft)

    def _prepare(self, ctx: RequestContext) -> _Turn:
        """Works out who asks, where the turn runs and the finished engine request."""
        start = self._now()
        mono_start = self._monotonic()
        stages = StageMarks(self._monotonic if self._request_timing is not None else None, mono_start)
        # Transcribed after the processing mark is on, so progress stays visible while it runs.
        if ctx.files:
            ctx = replace(ctx, files=transcribe_files(ctx.files, self._transcriber))

        basis = self._basis.resolve(ctx)
        principal, config, tier, tools, delegation = basis
        model = self._access.model_for(principal)
        effort = self._access.effort_for(principal, ctx.text)
        stages.mark("turn_basis")

        light_turn = self._composition.light_workdir_for(config, principal)
        # Resolved so the recorded path means the same thing in the check
        # process, which has its own current directory.
        if light_turn is not None:
            workdir = light_turn.resolve()
        else:
            workdir = (config.workdir if (config and config.workdir) else self._default_workdir).resolve()
        rich = channel_is_rich(config)
        channel_mode = config.mode if config else "default"
        channel_slug = slug_for(ctx.channel, config)
        chat_level = config.chat if config else "normal"
        # A DM has no threads: every message is a top-level message with its
        # own ts, so thread scope would mint a fresh session per message and
        # the conversation would never carry. The config default (THREAD) only
        # makes sense in a real channel; a DM with no config would otherwise
        # invert to thread.
        scope = scope_for(ctx.channel, config)

        key = session_key(ctx, scope)
        # The tier decides resumption too: a resumed session keeps the
        # instructions of the turn that opened it, so a delegated, bot or
        # non-owner turn must not pick up an owner's session (session/manager.py).
        # The instruction text and execution mode (-p or interactive) decide it
        # too: a resumed session keeps its opening prompt file and tool schema.
        # Only on an engine that keeps the opening instructions (claude); codex
        # and gemini re-send this turn's on resume, so comparing costs cache.
        engine = self._engine
        fingerprint = (
            self._composition.fingerprint(
                TurnView(ctx, principal, channel_mode, channel_slug, rich, chat_level, tier, delegation)
            )
            if not isinstance(engine, OpeningInstructionsEngine) or engine.resumes_with_opening_instructions()
            else ""
        )
        fingerprint = session_fingerprint(fingerprint, turn_runs_interactive(self._engine, principal, ctx.channel))
        # Keyed by the answering engine, so a switch opens a session with the whole thread.
        engine_name = self._engine.serving_name()
        decision = self._sessions.resolve(key, engine_name, tier, fingerprint, legacy_session_names(self._engine))
        stages.mark("session_resolve")
        meta_mode = meta_turn_for(ctx, decision, log=True)  # after the fingerprint: tools are not part of it
        tools = ToolSelection.forbid_all() if meta_mode == "block" else tools
        # Minted before the turn so the prompt can name the exact result file.
        # Leaving the name to the engine lets two watches share one file, and
        # then the check turn has no file to look at.
        run_id = self._new_run_id()
        # Separate from run_id, which names a result file and is re-minted for
        # the retry. This one has to survive the retry and the fallback so the
        # audit can group one request's attempts.
        request_id = self._new_request_id()

        # A resumed turn keeps the servers its session attached earlier
        # (core/mcp_routing.py).
        mcp_selection = select_mcp_servers(
            self._mcp_routing, ctx.text, decision.mcp_servers if decision.resume else "",
        )
        stages.mark("mcp_select")

        progress_log = (
            self._progress.log_path_for(config, ctx.channel, ctx.ts)
            if self._progress is not None else None
        )
        request = EngineRequest(
            prompt="",
            # Composed below: the tier note reads what this request can reach,
            # which the engine decides from the finished request.
            system_prompt="",
            session_id=decision.session_id,
            resume=decision.resume,
            model=model,
            effort=effort,
            workdir=workdir,
            tools=tools,
            requirements=self._execution_policy.requirements_for(
                config=config, tools=tools,
            ),
            readable_dirs=self._readable_dirs + self._attachment_dirs(ctx),
            trust_level=principal.trust,
            delegated=principal.delegated,
            progress_log=progress_log,
            request_id=request_id,
            turn_tier=tier,
            mcp_selection=mcp_selection,
            interactive_session=is_owner_dm_turn(principal, ctx.channel),
            # Opaque to the engine layer: forwarded only so an MCP server whose
            # turn_env names a `channel` key gets this turn's channel as env,
            # and one naming `turn_id` gets this turn's key for its audit row.
            turn_context={"channel": ctx.channel, "turn_id": f"{ctx.channel}:{ctx.ts}"},
            engine_env=self._env.for_turn(
                ctx, basis._replace(tools=tools), resume=decision.resume, start=start,
                advisor_active=self._composition.advisor_active(ctx, principal, config, delegation),
            ),
        )
        # Counted rather than derived: the reset is the only trace a broken
        # resume leaves, and without it nothing can say how often context is
        # lost.
        context_reset = decision.reset_reason in (THRESHOLD_RESET_REASON, SYSTEM_PROMPT_RESET_REASON)
        stages.mark("request_build")
        turn = _Turn(
            excerpts="", excerpt_paths=(), retrieval_audit={},
            ctx=ctx, start=start, mono_start=mono_start, stages=stages, principal=principal,
            model=model, effort=effort, config=config, workdir=workdir, rich=rich,
            flat=reply_is_flat(config, ctx.ts, ctx.thread_ts),
            broadcast=bool(config and config.broadcast_reply),
            channel_mode=channel_mode, channel_slug=channel_slug, chat_level=chat_level,
            scope=scope, tier=tier, tools=tools, delegation=delegation, key=key,
            fingerprint=fingerprint, decision=decision, run_id=run_id,
            mcp_selection=mcp_selection, progress_log=progress_log, request=request,
            reach=turn_reach(self._engine, request),
            context_reset=context_reset,
            context_reset_reason=decision.reset_reason if context_reset else "",
        )
        self._warm.start(turn)
        try:
            return self._warm.finish(turn)
        except BaseException:
            self._warm.cancel(request.request_id)
            raise

    def _run_engine(self, turn: _Turn) -> None:
        """Runs the engine, once more on a fresh session when the resumed one broke."""
        # Covers the retry too: a new-session retry is the same wait for the
        # person watching, and closing the display between the two attempts
        # would read as the request having finished.
        turn.ack = self._ack.watcher(turn)
        with self._progress_session(turn), turn.ack or nullcontext():
            self._invoke(turn)
            if (budget := self._retry.budget(turn, self._monotonic() - turn.mono_start, self._auto_resume)) is not None:
                self._retry_on_new_session(turn, budget)
                self._invoke(turn)

        turn.stages.mark("engine")
        turn.elapsed = self._now() - turn.start
        turn.mono_elapsed = self._monotonic() - turn.mono_start
        # Called once here, before branching into success/failure/silent — calling
        # it in each branch would report the same request multiple times.
        self._report_if_slow(turn)
        turn.timing = self._time_breakdown(turn)
        turn.response = self._finish_review.review(turn, self._inspector.with_actual_model(turn))
        turn.calls = [turn.response]
        turn.stages.mark("finish_review")

    def _invoke(self, turn: _Turn) -> None:
        # Bracketing each engine call lets the audit row tell bot-side
        # preparation from engine startup. The retry overwrites both, so a
        # failed first attempt is booked as pre-engine time.
        turn.stages.mark("launch_prep")
        turn.engine_start = self._timing_stamp()
        turn.response = self._invoker.invoke(turn.request)
        turn.engine_end = self._timing_stamp()

    def _retry_on_new_session(self, turn: _Turn, timeout_sec: float) -> None:
        ctx = turn.ctx
        turn.decision = self._sessions.reset(
            turn.key, engine=self._engine.serving_name(), tier=turn.tier, fingerprint=turn.fingerprint,
        )
        turn.context_reset = True
        turn.context_reset_reason = "retry"
        # The new session has seen only this turn's excerpts.
        self._excerpts.restart(turn.key, turn.excerpt_paths)
        prompt = self._prompt.build(ctx, turn.scope, turn.decision)
        # A fresh name: the first attempt may already have launched the
        # background command, and reusing the name puts two processes
        # on one result file.
        turn.earlier_run_id = turn.run_id
        turn.run_id = self._new_run_id()
        # The new session never saw the first attempt, and the thread
        # transcript holds nothing of it either since it never posted.
        # Without this note the retry starts the same work again: a dag
        # trigger runs twice.
        earlier_note = self._watch_follow_up.earlier_launch_note(turn.earlier_run_id)
        if earlier_note:
            prompt = f"{prompt}\n\n{earlier_note}"
        # The tier and delegation go again: without them the retry loses
        # the note and the delegation section the first attempt had.
        system_prompt, budget_report, header, knowledge = self._composition.system_prompt(turn, resumed=False)
        turn.request = replace(
            turn.request, session_id=turn.decision.session_id, resume=False, timeout_sec=timeout_sec,
            prompt=with_request_header(header, prompt),
            system_prompt=system_prompt, budget_report=budget_report,
            review_knowledge=knowledge, engine_env=self._warm.engine_env(turn),
        )

    def _finish_failed(self, turn: _Turn) -> HandleOutcome:
        ctx, response = turn.ctx, turn.response
        failure = response.failure_reason or "엔진 실행 실패"
        if response.user_facing and response.body.strip():
            try:
                _post_once_more(
                    lambda: self._publisher.post(
                        ctx.channel, ctx.thread_ts, response.body, turn.rich,
                        flat=turn.flat, **turn.broadcast_kwargs,
                    )
                )
            except Exception:  # the engine failure is what this turn records
                log.exception("엔진 실패 안내 게시 실패 : %s %s", ctx.channel, ctx.ts)
        timeout = self._auto_resume.on_timeout(
            turn, lambda t: self._publisher.post_receipt(ctx.channel, ctx.thread_ts, t, turn.rich, flat=turn.flat))
        self._record(turn, failure=failure, failure_detail=response.failure_detail)  # failures spend tokens too
        self._auto_resume.take_reservation(ctx, turn.start)
        return HandleOutcome(ok=False, failure=failure, resumed=timeout.resumed, answered=timeout.answered)

    def _settle_session(self, turn: _Turn) -> None:
        """Keeps the session the engine answered on and reruns a silence the turn owes an answer."""
        ctx, key = turn.ctx, turn.key
        response = turn.response
        # Only adopt the engine's session ID after success — resuming from a
        # failed run's session ID would break the next request too.
        if response.session_id and self._sessions.adopt_engine_session(
            key, turn.decision.session_id, response.engine or self._engine.serving_name(), response.session_id
        ):
            turn.decision = replace(turn.decision, session_id=response.session_id)

        self._sessions.touch(key, ctx.ts)
        try:
            self._sessions.record_turn(
                key, turn.decision.session_id,
                mcp_servers=encode_servers(turn.mcp_selection),
                context_tokens=_per_call_context_tokens(response),
            )
        except Exception:  # a failed record must not block the answer
            log.warning("세션 컨텍스트 기록 실패", exc_info=True)

        warning = turn_token_warning(response, self._turn_token_warn)
        if warning:
            log.warning("%s (채널 %s)", warning, ctx.channel)

        self._reply.rerun_silences(turn)

    def _postprocess(self, turn: _Turn) -> _Draft | None:
        """Guards and control tags over the answer. None when it has no settled recipient."""
        ctx = turn.ctx
        body, previous_body = self._reply.absorb_late_addendum(
            ctx, turn.scope, turn.decision, turn.request, turn.response, turn.calls,
            turn,
        )
        body, watch_desc, watch_due_raw = self._reply.apply_guards(
            body, ctx, turn.principal, turn.request, turn.decision, previous_body, turn.calls, turn.start,
        )
        closing = is_closing_reply(body)
        if closing:
            body, watch_desc = self._reply.drop_closing_conflicts(body, watch_desc, ctx)
        body, resume = take_resume_signal(body)
        body = self._reply.apply_ask_tag(body, ctx, closing=closing)
        # The model ends a reply that needs no watch with `[[NOWATCH]]`; it is a
        # signal, not content. Strip it here, after guards and the ask tag, so
        # it never reaches the channel in any render path.
        body, had_nowatch = take_nowatch_tag(body)
        # Resolve the trailing `[[RECIPIENT:...]]` tag before the generic
        # marker strip: a bot recipient gets its leading mention forced here,
        # and with enforcement on a missing tag withholds the body entirely so
        # the owner never relays an answer to the wrong party. Runs
        # after ASK/NOWATCH are taken so the tag the resolver sees is trailing.
        body, blocked_recipient, recipient = self._reply.resolve_recipient(body, ctx)
        if blocked_recipient:
            body, blocked_recipient, recipient = self._reply.retry_recipient_tag(
                body, ctx, turn.request, turn.decision, turn.response, turn.calls,
            )
        if (blocked_recipient and ctx.user in self._owner_ids and not ctx.from_bot
                and take_recipient_tag(body)[0].strip()):
            # On an owner turn the asker is the owner, so ASKER can't reach a
            # wrong party; publish to the owner rather than drop the body.
            held, _ = take_recipient_tag(body)
            body, blocked_recipient, recipient = self._reply.resolve_recipient(
                f"{held.rstrip()}\n[[RECIPIENT:ASKER]]", ctx)
            self._audit.record(
                IncidentKind.MISSING_RECIPIENT_RETRY.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, attempted=False, ok=True,
                recovered=not blocked_recipient, tag="owner_fallback",
            )
        if blocked_recipient:
            return None
        return _Draft(
            body=body, watch_desc=watch_desc, watch_due_raw=watch_due_raw,
            closing=closing, had_nowatch=had_nowatch, recipient=recipient, resume=resume,
        )

    def _publish(self, turn: _Turn, draft: _Draft) -> HandleOutcome:
        """Renders the answer for Slack, posts it and books what follows from it."""
        ctx = turn.ctx
        body = self._reply.strip_publish_markers(draft.body, ctx)
        # After the markers are taken: the notice must not sit between the body
        # and a trailing tag the strip reads from the end.
        body = self._reply.recover_unposted_render(body, ctx, turn.request, turn.decision, turn.calls)
        body, image_ts = self._reply.post_generated_images(body, ctx, turn.start, turn.calls, turn.flat)
        footer_config = self._channels.get(ctx.channel)

        # One value feeds both the ETA line and the stored report_due_at.
        next_check_at = self._watch_follow_up.next_check_at(draft.watch_due_raw)
        body = self._watch_follow_up.with_watch_eta(
            body, draft.closing, draft.watch_desc, turn.run_id, turn.earlier_run_id,
            draft.watch_due_raw, next_check_at,
        )
        resume = self._auto_resume.plan(turn, draft.resume, draft.closing, bool(draft.watch_desc))
        body = resume.with_notice(body)
        unfootered_body = body

        def with_footer(text: str) -> str:
            return self._with_footer(turn, footer_config, text)

        body = with_footer(body)
        # Right before the post, confirm the question is still in its thread.
        # If the asker deleted it mid-turn, the intake coordinates now point at
        # whatever thread took its place, and posting there strands the answer
        # among strangers' messages. Only a definite
        # deletion (``alive`` is False) withholds; an unknown (None) publishes,
        # so a lookup hiccup never discards a good answer. The check sits here,
        # last, so no later rewrite step can re-widen the gap it closes.
        turn.stages.mark("post_prep")
        origin_gone = self._origin.gone_before_post(ctx)
        turn.stages.mark("origin_check")
        if origin_gone:
            self._audit.record(
                IncidentKind.ORIGIN_DELETED.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, snippet=body[:300],
                ack_retracted=self._ack.retract(turn),
            )
            self._record(turn)
            return HandleOutcome(ok=True)

        delivery = self._deliver(turn, body, image_ts)
        turn.stages.mark("post")
        # An answer Slack never took would read as said in the next turn's
        # ledger and as training material in the archive.
        if delivery.posted:
            _answer_posted.set(True)
            self._archive_response(ctx, body, turn.response, turn.elapsed)
            self._append_ledger(ctx, delivery.body)
        self._audit_handoff_claim(ctx, unfootered_body, turn.response, turn.decision)
        self._reply.record_delegation(ctx, turn.principal, draft.recipient, delivery.parts, delivery.body)
        if delivery.body == body and not turn.fast_path:
            self._correct_after_post(ctx, turn.principal, unfootered_body, with_footer, delivery.parts, turn.rich)

        self._record(
            turn,
            # The format review rewrites a message from this body: on a
            # rich channel Slack only hands back the notification
            # preview, and without the stored body it must not
            # rewrite at all (review/records.py).
            answer=_AnswerFields(body=delivery.body, question=ctx.text, parts=delivery.parts),
            posted=delivery.posted,
        )
        watching = self._watch_follow_up.follow_up(turn, draft, next_check_at)
        resumed = resume.commit(delivery.posted, watching)
        self._report_blocked_tools(turn.response, turn.decision, turn.workdir, turn.start, ctx)
        # The final mark belongs to the worker: it owns queue completion and the
        # buried-message groups, and marking here too duplicates the Slack call
        # and lets the worker's done mark overwrite the watch mark.
        # watching=True keeps the message out of the done state, which would
        # exclude it from catch-up recovery.
        if delivery.error:
            return HandleOutcome(
                ok=True, posted_ts=delivery.ts, watching=watching,
                post_failed=True, failure=f"게시 실패 : {delivery.error}",
            )
        return HandleOutcome(ok=True, posted_ts=delivery.ts, watching=watching, resumed=resumed)

    def _with_footer(self, turn: _Turn, footer_config: ChannelConfig | None, text: str) -> str:
        # # Waiting time runs from the request message to the post; timing only the
        # # engine would omit queue wait and review/rewrite time.
        publisher = self._publisher
        response = turn.response
        shown_model = self._inspector.footer_model(turn.model, response)
        model_footer = footer_config is None or footer_config.model_footer
        if (
            model_footer and footer_config is not None and footer_config.stats_footer
            and isinstance(publisher, StatsFooterPublisher)
        ):
            # The stats footer already carries the elapsed line.
            extra: dict[str, Any] = {}
            subagents = self._inspector.footer_subagents(response, turn.decision, turn.workdir, turn.start)
            if subagents is not None:
                extra["subagents"] = subagents
            usage_names = self._inspector.footer_tool_usage(response, turn.decision, turn.workdir, turn.start)
            if usage_names is not None:
                extra["tools_used"], extra["tools_blocked"] = usage_names
            failed_names = self._inspector.footer_failed_tools(response, turn.decision, turn.workdir, turn.start)
            if failed_names:
                extra["tools_failed"] = failed_names
            return publisher.apply_stats_footer(
                text, shown_model, turn.rich, elapsed=self._request_total_sec(turn.ctx, turn.elapsed),
                effort=turn.effort, usage=response.usage, **extra)
        # Elapsed goes on before the model line, so the two end up in the
        # same order as in the stats footer and the model-written copy the
        # line regex strips is still at the end when it runs.
        if (
            self._owner_elapsed_footer and turn.principal.trust is TrustLevel.OWNER
            and isinstance(publisher, ElapsedFooterPublisher)
        ):
            text = publisher.apply_elapsed_footer(
                text, turn.rich, elapsed=self._request_total_sec(turn.ctx, turn.elapsed))
        if not model_footer:
            return text
        return publisher.apply_elapsed_model_line(text, shown_model, turn.rich)

    def _deliver(self, turn: _Turn, body: str, image_ts: str | None) -> _Delivery:
        ctx = turn.ctx
        posted_ts = ""
        parts: tuple[str, ...] = ()
        # What the posted message holds. The merger writes the body as is; the
        # publisher turns ```csv blocks into a file note first.
        posted_body = body
        # A file the engine posted itself already sits in the thread as a
        # reply. Writing the answer over it keeps one reply holding both the
        # file and the answer. flat replies go to the channel, not the thread
        # the tool posted into, so they post as usual.
        mergeable = not (turn.flat or turn.fast_path)
        if self._tool_post_merger is not None and mergeable and self._inspector.tool_post_may_exist(turn, image_ts):
            if image_ts:
                # The upload just ran; the thread may not list its message yet.
                posted_ts = self._tool_post_merger.merge(
                    ctx.channel, ctx.thread_ts, turn.start, body, turn.rich, target_ts=image_ts,
                ) or ""
            else:
                posted_ts = self._tool_post_merger.merge(
                    ctx.channel, ctx.thread_ts, turn.start, body, turn.rich,
                ) or ""
            turn.stages.mark("tool_post_merge")
            # The merged answer is the tool's reply itself, one message.
            parts = (posted_ts,) if posted_ts else ()
        if posted_ts:
            return _Delivery(posted=True, ts=posted_ts, parts=parts, body=posted_body)
        error = ""
        try:
            receipt = _post_once_more(
                lambda: self._publisher.post_receipt(
                    ctx.channel, ctx.thread_ts, body, turn.rich,
                    flat=turn.flat, **turn.broadcast_kwargs,
                )
            )
        except Exception as exc:  # the turn is done; only its delivery failed
            log.exception("답 게시 실패 : %s %s", ctx.channel, ctx.ts)
            receipt = None
            error = str(exc) or exc.__class__.__name__
        if receipt is None:
            return _Delivery(posted=False, ts="", parts=(), body=posted_body, error=error)
        return _Delivery(
            posted=True, ts=receipt.parent_ts, parts=receipt.message_ts,
            body=receipt.body or posted_body, error=error,
        )

    def _report_blocked_tools(
        self, response: EngineResponse, decision: SessionDecision,
        workdir: Path | None, start: float, ctx: RequestContext,
    ) -> None:
        # Off the answer's path: a blocked-tool alert and heal turn must never
        # delay or fail the reply that is already up.
        callbacks = [
            (cb, label) for cb, label in (
                (self._blocked_selfheal, "차단 도구 셀프 해소"),
                (self._command_fail_notify, "명령 반복 실패 알림"),
            ) if cb is not None
        ]
        if not callbacks:
            return
        session = response.session_id or decision.session_id or ""
        if not session:
            return
        engine = response.engine or self._engine.name
        channel, ts = ctx.channel, ctx.ts

        for callback, label in callbacks:
            def run(callback: Callable[[str, str, Path | None, float, str, str], None] = callback,
                    label: str = label) -> None:
                try:
                    callback(engine, session, workdir, start, channel, ts)
                except Exception:
                    log.warning("%s 실패 channel=%s", label, channel, exc_info=True)

            self._spawn(run)

    def _correct_after_post(
        self, ctx: RequestContext, principal: Any, body: str,
        with_footer: Callable[[str], str], answer_parts: Sequence[str], rich: bool,
    ) -> None:
        """settings.figurative_after_post: run the figurative check on the
        posted body and rewrite the message when it changed something. Only a
        one-message reply: chat.update touches one ts. A failure keeps the
        posted text and is logged; it never touches the turn's outcome."""
        corrector = self._post_corrector
        if corrector is None or len(answer_parts) != 1 or not body.strip():
            return
        ts = answer_parts[0]
        guard_ctx = GuardContext(
            channel=ctx.channel, thread_ts=ctx.thread_ts, asker_id=ctx.user,
            is_owner=ctx.user in self._owner_ids, owner_user_id=self._owner_user_id,
            request_text=ctx.text,
        )

        def run() -> None:
            started = self._monotonic()
            try:
                result = corrector.apply(body, guard_ctx)
                if not result.changed:
                    return
                self._publisher.update(ctx.channel, ts, with_footer(result.body), rich)
                self._audit.record(
                    IncidentKind.FIGURATIVE_FIX.value, channel=ctx.channel, thread_ts=ctx.thread_ts,
                    mode=result.detail.get("mode"), fixes=result.detail.get("fixes"),
                    after_post=True, ts=ts, elapsed_sec=round(self._monotonic() - started, 1),
                )
            except Exception:  # the answer is already up
                log.warning("게시 뒤 교정 실패 channel=%s ts=%s", ctx.channel, ts, exc_info=True)

        self._spawn(run)

    def _audit_handoff_claim(
        self, ctx: RequestContext, body: str, response: EngineResponse, decision: SessionDecision,
    ) -> None:
        # Audit only; a failure here never touches the answer that is already up.
        if self._turn_tools is None:
            return
        try:
            if find_handoff_claim(body, self._other_bot_names) is None:
                return
            session = response.session_id or decision.session_id or ""
            tools = self._turn_tools(response.engine or self._engine.name, session) if session else None
            claim = handoff_claim_unbacked(body, tools, self._other_bot_names)
            if claim is not None:
                self._audit.record(
                    IncidentKind.HANDOFF_CLAIM_UNBACKED.value, channel=ctx.channel,
                    thread_ts=ctx.thread_ts, session_id=session, claim=claim[:200],
                )
        except Exception:
            log.warning("위임 주장 점검 실패", exc_info=True)

    def _archive_response(
        self, ctx: RequestContext, body: str, response: EngineResponse, elapsed: float,
    ) -> None:
        # The message is already sent; an archive failure must not flip this to a failure.
        if self._response_archive is None:
            return
        try:
            self._response_archive.record(
                # Re-read rather than reuse the slug pinned at the start of the
                # request: a rename that lands mid-request already moved the
                # archive directory, and writing the old name recreates the
                # directory that was just emptied.
                channel_slug=slug_for(ctx.channel, self._channels.get(ctx.channel)),
                user=ctx.user,
                thread_ts=ctx.thread_ts,
                question=ctx.text,
                body=body,
                ok=True,
                # Not response.elapsed: some engines (codex) never fill it in.
                elapsed_sec=elapsed,
                turns=response.turns,
            )
        except Exception:
            log.exception("응답 기록에 실패했다")

    def _append_ledger(self, ctx: RequestContext, answer: str) -> None:
        # The answer is already up; a ledger failure must not touch the outcome.
        if self._thread_ledger is None:
            return
        try:
            self._thread_ledger.append(
                ctx.channel, ctx.thread_ts,
                ts=ctx.ts, asker=ctx.user, question=ctx.text, answer=answer,
            )
        except Exception:
            log.warning("스레드 장부 기록에 실패했다", exc_info=True)

    def _record(
        self,
        turn: _Turn,
        *,
        failure: str = "",
        failure_detail: FailureDetail = NO_DETAIL,
        answer: _AnswerFields | None = None,
        # Whether Slack took the answer. Left out where no answer was meant to
        # go up, so a missing key never reads as a failed post.
        posted: bool | None = None,
    ) -> None:
        """The request row of a turn that reached the engine."""
        ctx, decision, response = turn.ctx, turn.decision, turn.response
        model_usage = _turn_model_usage(turn.calls)
        extra: dict[str, Any] = {CONTEXT_RESET_RAW_KEY: turn.context_reset}
        if posted is not None:
            extra["posted"] = posted
        if turn.timing is not None:
            extra["time_breakdown"] = turn.timing.as_audit_dict()
            extra.update(turn.timing.tool_audit_fields())
            turn.stages.mark("pre_record")
            extra["stage_sec"] = turn.stages.as_audit_dict()
            extra["e2e_sec"] = e2e_audit(
                ctx, turn.stages, start=turn.start, elapsed=turn.elapsed, record_at=self._now())
            if self._stage_spans is not None and posted:
                self._stage_spans.publish(ctx.channel, ctx.ts, turn.start, extra["stage_sec"])
        if turn.context_reset and turn.context_reset_reason:
            extra["context_reset_reason"] = turn.context_reset_reason
        # Left out when unknown, the same way model_actual is, so a missing key
        # never reads as "read".
        if turn.tier:
            extra["tier"] = turn.tier
        if answer is not None:
            extra.update(answer=answer.body, question=answer.question)
            # The answer's own message ts, not the thread parent post()
            # returns: matching on the parent picked a later reply's record
            # when the parent itself was flagged. Every chunk is
            # kept so a review of a later chunk knows it is only a part.
            if answer.parts:
                extra["answer_ts"] = answer.parts[0]
                extra["answer_parts"] = list(answer.parts)
        extra[TRUNCATED_RAW_KEY] = _truncated(response)
        # Absent rather than empty when unknown: an empty value would read as
        # "same as asked" in the troubleshooting table.
        if response.model_actual:
            extra["model_actual"] = response.model_actual
        plan_session = (model_usage.session_id if model_usage else None) or decision.session_id
        model_usage_record = model_usage_audit(model_usage.table) if model_usage else None
        if model_usage_record:
            extra[MODEL_USAGE_KEY] = model_usage_record
            # The session the table counts. After a context reset or a
            # failed run it can differ from the row's session_id, and the
            # rollup subtracts within one session.
            if plan_session:
                extra[MODEL_USAGE_SESSION_KEY] = plan_session
        if failure:
            extra["failure"] = failure
        if failure_detail:
            extra["failure_detail"] = str(failure_detail)
        extra.update(self._route_shadow_fields(ctx, decision.resume))
        extra.update(execution_audit_fields(turn.request.interactive_session, response.raw))
        extra.update(auto_resume_audit_fields(ctx), **turn.auto_resume_audit, **turn_contention_fields())
        if turn.ack is not None:
            extra.update(turn.ack.outcome.audit_fields())
        extra.update(turn.fast_path)
        self._audit.record_request(
            channel=ctx.channel,
            thread_ts=ctx.thread_ts,
            message_ts=ctx.ts,
            session_id=decision.session_id,
            resumed=decision.resume,
            model=turn.model,
            effort=turn.effort,
            elapsed=turn.elapsed,
            ok=not failure,
            first_reaction_sec=first_reaction_sec(ctx),
            queue_wait_sec=queue_wait_sec(ctx),
            usage=response.usage.as_audit_dict() if response.usage is not None else None,
            user=ctx.user,
            turns=response.turns,
            **extra,
        )

    def _route_shadow_fields(self, ctx: RequestContext, resumed: bool) -> dict[str, Any]:
        """Router fields for the request row and the progress ETA; errors go to `route_error`."""
        try:
            decision = route(
                ctx.text, ctx.channel, ThreadContext(has_prior_bot_reply=resumed),
                call_names=self._call_names, other_bot_names=self._other_bot_names,
            )
        except Exception as exc:  # a router failure must not block the request
            log.warning("라우터 실행 실패", exc_info=True)
            return {"route_error": f"{type(exc).__name__}: {exc}"[:200]}
        return {
            "route_workflow_id": decision.workflow_id, "router_version": decision.router_version,
            "route_reason": decision.reason, "route_matched": decision.matched, **decision.shadow_fields(),
        }

    def _time_breakdown(self, turn: _Turn) -> RequestTiming | None:
        if self._request_timing is None:
            return None
        response = turn.response
        try:
            timing = self._request_timing.compute(
                engine=response.engine,
                session_id=response.session_id or turn.decision.session_id or "",
                start=turn.start,
                engine_start=turn.engine_start,
                engine_end=turn.engine_end,
                end=turn.start + turn.elapsed,
                queue_wait_sec=pickup_wait_sec(turn.ctx, turn.start), mono_elapsed=turn.mono_elapsed,
            )
            return with_engine_tail(timing, engine_tail_sec(response.raw or {}))
        except Exception:  # the audit row must still be written
            log.exception("요청 시간 분해에 실패했다")
            return None

    def _timing_stamp(self) -> float:
        """The clock, read only when a breakdown will use it: an unwired
        pipeline keeps the clock reads it had before."""
        return self._now() if self._request_timing is not None else 0.0

    def _request_total_sec(self, ctx: RequestContext, fallback: float) -> float:
        """Falls back to the passed value when ts cannot be read."""
        try:
            total = self._now() - float(ctx.ts)
        except (TypeError, ValueError):
            return fallback
        return max(fallback, total)

    def _record_best_effort(self, ctx: RequestContext, failure: str) -> None:
        # No EngineResponse survived the exception that got us here, so
        # turns stays unset (unknown) — never 0, which would claim a real value.
        try:
            self._audit.record_request(
                channel=ctx.channel,
                thread_ts=ctx.thread_ts,
                message_ts=ctx.ts,
                session_id="",
                resumed=False,
                model="",
                effort="",
                elapsed=0.0,
                ok=False,
                user=ctx.user,
                failure=failure,
            )
        except Exception as exc:  # noqa: BLE001 — an audit-log failure must not mask the original processing failure
            log.warning("최소 감사 기록 실패 : %s", exc)


_Posted = TypeVar("_Posted")


def _post_once_more(post: Callable[[], _Posted]) -> _Posted:
    """Runs a post, and once more if it failed before anything went up.

    A post cut off midway is not repeated: its first chunks are already in
    the thread.
    """
    try:
        return post()
    except PartialPostError:
        raise
    except Exception as first:  # noqa: BLE001 - one retry for any send failure, the second one propagates
        log.warning("게시 실패, 한 번 더 시도한다 : %s", first)
        return post()


def _truncated(response: EngineResponse) -> bool:
    return response.raw.get(TRUNCATED_RAW_KEY) is True
