"""Handles a request end to end: session resolution, prompt assembly, engine
call, guard corrections, and posting to Slack. Implements
``core.ports.RequestHandler`` so the worker only needs to know ``HandleOutcome``.
"""

from __future__ import annotations

import logging
import threading
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from pathlib import Path

from ..auth.execution_policy import ExecutionPolicy
from ..config.channel import (
    channel_is_rich,
    reply_is_flat,
)
from ..config.channel import channel_slug as slug_for
from ..engine.base import (
    EngineRequest,
)
from ..engine.session_carry import SessionCarry
from ..engine.tool_selection import ToolSelection
from ..engine.turn_cancel import turn_stopped
from ..prompt.sections import (
    is_silent,
    silent_reason,
)
from ..session.manager import (
    SYSTEM_PROMPT_RESET_REASON,
    THRESHOLD_RESET_REASON,
)
from ..slack.transcribe import transcribe_files
from .auto_resume import AutoResume
from .context import RequestContext
from .mcp_routing import encode_servers, select_mcp_servers
from .meta_turn import meta_turn_for
from .origin_probe import OriginCheck
from .pipeline_ack import AckShared, AckTarget, IntakeAckStage
from .pipeline_after_post import AfterPost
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
from .pipeline_greeting import GreetingReplies, GreetingShared, GreetingStage
from .pipeline_notes import tier_note_retarget, turn_reach, with_request_header
from .pipeline_ports import (
    AuditPort,
    OpeningInstructionsEngine,
)
from .pipeline_prompt import UserPrompt
from .pipeline_publish import PublishShared, PublishStage
from .pipeline_record import TurnRecorder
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
from .pipeline_slow import slow_request_meta
from .pipeline_warm import PrepareShared, WarmStage
from .pipeline_watch import WatchFollowUp
from .ports import HandleOutcome
from .present_people import PresentPeople
from .session_turns import SessionTurnLocks, scope_for, session_key
from .timeout_retry import RetryPolicy
from .turn_basis import TurnBasisResolver
from .turn_composition import CompositionShared, TurnComposition, TurnView
from .turn_decisions import (
    is_owner_dm_turn,
    legacy_session_names,
    session_fingerprint,
    switched_to_secondary,
    turn_runs_interactive,
    turn_token_warning,
)
from .turn_routing import TurnRoute, route_turn
from .turn_state import _Turn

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


class RequestPipeline:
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
        self._auto_resume = policy.auto_resume or AutoResume.disabled()
        self._retry = RetryPolicy(policy.request_timeout_sec, core.session_manager)
        self._mcp_routing = policy.mcp_routing
        self._turn_routing = policy.turn_routing
        self._turn_token_warn = policy.turn_token_warn
        self._access = core.access_policy
        self._sessions = core.session_manager
        self._engine = core.engine
        self._invoker = core.invoker
        self._audit = core.audit
        self._channels = core.channels
        self._default_workdir = facts.default_workdir
        self._new_run_id = seams.new_run_id
        self._new_request_id = seams.new_request_id
        self._slow_reporter = inspect.slow_reporter
        self._execution_policy = policy.execution_policy or ExecutionPolicy()
        self._readable_dirs = facts.readable_dirs
        self._progress = records.progress
        self._now = seams.now
        self._monotonic = seams.monotonic
        self._transcriber = delivery.transcriber
        self._thread_files = delivery.thread_files
        self._transcript_file = plan.transcript_file
        self._upload_outbox = delivery.upload_outbox
        self._people = PresentPeople(people.participants, seams.monotonic)
        self._flow = TurnFlow(core.engine, facts, plan, delivery.awaiting)
        self._basis = TurnBasisResolver(core, policy.tool_policy, people.asker_is_bot)
        self._ack = IntakeAckStage(core, ack, AckShared(
            basis=self._basis, flow=self._flow, origin_alive=delivery.origin_alive,
            transcript_file=plan.transcript_file, now=seams.now,
        ))
        self._env = EngineEnv(
            core=core, facts=facts, policy=policy,
            shared=EnvShared(
                flow=self._flow, name_resolver=people.name_resolver, stage_spans=records.stage_spans,
                upload_outbox=delivery.upload_outbox,
            ),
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
        greeting_replies = GreetingReplies()
        self._prompt = UserPrompt(
            core, facts, people, thread_ledger=records.thread_ledger, greeting_replies=greeting_replies,
        )
        self._warm = WarmStage(core, plan, PrepareShared(
            flow=self._flow, composition=self._composition, excerpts=self._excerpts, prompt=self._prompt,
        ))
        self._watch_follow_up = WatchFollowUp(core=core, delivery=delivery, watch=watch, seams=seams)
        self._inspector = TurnInspector(core.engine, inspect)
        self._finish_review = FinishReview(core, inspect.codex_review, seams.monotonic)
        self._recorder = TurnRecorder(core, facts, inspect, records, seams)
        self._outcomes = FinishOutcomes(core.audit, self._auto_resume, self._recorder.record)
        self._after_post = AfterPost(core, facts, inspect, policy.post_corrector, seams)
        self._publish = PublishStage(core, facts, delivery, seams.now, PublishShared(
            reply=self._reply, watch_follow_up=self._watch_follow_up, inspector=self._inspector, origin=self._origin,
            ack=self._ack, auto_resume=self._auto_resume, recorder=self._recorder,
            after_post=self._after_post, transcript_file=plan.transcript_file,
        ))
        self._greeting = GreetingStage(core, policy.greeting, facts.default_workdir, seams, GreetingShared(
            basis=self._basis, outcomes=self._outcomes, reply=self._reply, publisher=self._publish,
            recorder=self._recorder, replies=greeting_replies, awaiting=delivery.awaiting, chat=policy.chat,
        ))

    def handle(self, ctx: RequestContext) -> HandleOutcome:
        try:
            with self._session_turns.turn(ctx.channel, ctx.thread_ts, self._channels.get(ctx.channel)):
                return self._handle(ctx)
        except Exception as exc:
            failure = str(exc) or exc.__class__.__name__
            # With the reason string alone there is no way to tell where it
            # came from.
            log.exception("요청 처리 실패 : %s %s", ctx.channel, ctx.ts)
            self._recorder.record_unstarted(ctx, failure)
            self._publish.failure_notice(ctx, exc)
            return HandleOutcome(ok=False, failure=failure, resumed=self._auto_resume.take_reservation(ctx))
        finally:
            # A failed or stopped turn posts no file, and a retry must not find its leftovers.
            if self._upload_outbox is not None:
                self._upload_outbox.discard(ctx.key)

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

    def open_greeting(self) -> None:
        self._greeting.open()

    def close_greeting(self) -> None:
        self._greeting.close()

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

    def _with_thread_files(self, ctx: RequestContext) -> RequestContext:
        """Adds files from earlier thread messages when this message brought none of its own."""
        own = ctx.missed_files or any(not f.get("from_thread") for f in ctx.files)
        if self._thread_files is None or own or ctx.thread_ts == ctx.ts:
            return ctx
        known = {f.get("local_path") for f in ctx.files}
        found = self._thread_files(ctx.channel, ctx.thread_ts, ctx.ts)
        return replace(ctx, files=ctx.files + tuple(f for f in found if f.get("local_path") not in known))

    def _progress_session(self, turn: _Turn) -> AbstractContextManager[None]:
        """The progress display for this request, or a pass-through when it has none."""
        if self._progress is None or turn.progress_log is None:
            return nullcontext()
        return self._progress.turn_session(
            turn.ctx, turn.progress_log, lambda: shows_failure(turn),
            self._recorder.route_fields(turn.ctx, turn.decision.resume).get("route_workflow_id") or "",
            turn.eta_card,
        )

    def _handle(self, ctx: RequestContext) -> HandleOutcome:
        self._publish.begin()
        if (skipped := self._reply.skip_absorbed(ctx)) is not None:
            return skipped
        self._people.prefetch(ctx)
        if (greeted := self._greeting.greet(ctx)) is not None:
            return greeted
        turn = self._prepare(ctx)
        try:
            self._run_engine(turn)
        finally:
            self._warm.cancel(turn.request.request_id)
        self._forget_unrecorded_session(turn)
        if turn_stopped():
            return self._outcomes.stopped(turn)
        if not turn.response.ok:
            return self._publish.failed(turn)
        self._settle_session(turn)
        turn.stages.mark("settle_session")
        if is_silent(turn.response.body):
            # A silent answer still owes the picture the turn made.
            self._reply.upload_generated_images(turn.ctx, turn.start, [turn.response], turn.flat)
            return self._outcomes.silent(turn, silent_reason(turn.response.body))
        draft = self._publish.draft(turn)
        turn.stages.mark("postprocess")
        if draft is None:
            # No settled recipient, and a notice on a turn meant to stay quiet is
            # noise. The silent outcome still marks it done for catch-up.
            return self._outcomes.silent(turn)
        return self._publish.publish(turn, draft)

    def _session_fingerprint(self, view: TurnView) -> str:
        """The fingerprint a session opened by this turn on the serving engine carries."""
        engine = self._engine
        fingerprint = (
            self._composition.fingerprint(view)
            if not isinstance(engine, OpeningInstructionsEngine) or engine.resumes_with_opening_instructions()
            else ""
        )
        return session_fingerprint(
            fingerprint, turn_runs_interactive(self._engine, view.principal, view.ctx.channel),
        )

    def _never_created(self, engine: str, session_id: str, workdir: Path) -> bool:
        """The engine's file for the session is known and absent; an unknown place counts as created."""
        if self._transcript_file is None or not session_id:
            return False
        path = self._transcript_file(engine, session_id, workdir)
        return path is not None and not path.exists()

    def _prepare(self, ctx: RequestContext) -> _Turn:
        """Works out who asks, where the turn runs and the finished engine request."""
        start = self._now()
        mono_start = self._monotonic()
        stages = self._recorder.stage_marks(mono_start)
        ctx = self._with_thread_files(ctx)
        # Transcribed after the processing mark is on, so progress stays visible while it runs.
        if ctx.files:
            ctx = replace(ctx, files=transcribe_files(ctx.files, self._transcriber))

        basis = self._basis.resolve(ctx)
        principal, config, tier, tools, delegation = basis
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
        fingerprint = self._session_fingerprint(
            TurnView(ctx, principal, channel_mode, channel_slug, rich, chat_level, tier, delegation)
        )
        # Keyed by the answering engine, so a switch opens a session with the whole thread.
        engine_name = self._engine.serving_name()
        if self._never_created(engine_name, self._sessions.unfinished_session(key), workdir):
            decision = self._sessions.reset(key, engine_name, tier, fingerprint)
        else:
            decision = self._sessions.resolve(key, engine_name, tier, fingerprint, legacy_session_names(self._engine))
        stages.mark("session_resolve")
        model = self._access.model_for(principal)
        route = route_turn(
            self._turn_routing, ctx.text, TurnRoute(model, self._access.effort_for(principal, ctx.text)),
            low_allowed=not (decision.resume or ctx.files), model_pinned=bool(config and config.model),
        )
        model, effort = route.model, route.effort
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
            carry=SessionCarry(engine_name),
            model=model,
            effort=effort,
            fallback_model=route.fallback_model,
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
        # The card is closed: a later rerun must not write a log nobody reads or deletes.
        turn.request = replace(turn.request, progress_log=None)

        turn.stages.mark("engine")
        turn.elapsed = self._now() - turn.start
        turn.mono_elapsed = self._monotonic() - turn.mono_start
        # Called once here, before branching into success/failure/silent — calling
        # it in each branch would report the same request multiple times.
        self._report_if_slow(turn)
        turn.timing = self._recorder.time_breakdown(turn)
        turn.response = self._finish_review.review(turn, self._inspector.with_actual_model(turn))
        turn.calls = [turn.response]
        turn.stages.mark("finish_review")

    def _invoke(self, turn: _Turn) -> None:
        # Bracketing each engine call lets the audit row tell bot-side
        # preparation from engine startup. The retry overwrites both, so a
        # failed first attempt is booked as pre-engine time.
        turn.stages.mark("launch_prep")
        turn.engine_start = self._recorder.stamp()
        turn.response = self._invoker.invoke(turn.request)
        turn.engine_end = self._recorder.stamp()
        if turn.response.model_asked == turn.request.fallback_model:
            self._drop_raised_model(turn)

    @staticmethod
    def _drop_raised_model(turn: _Turn) -> None:
        """Leaves the hard model for good: reruns, the footer and the audit row take the default one."""
        if turn.request.fallback_model:
            turn.model = turn.request.fallback_model
            turn.request = replace(turn.request, model=turn.model, fallback_model="")

    def _retry_on_new_session(self, turn: _Turn, timeout_sec: float) -> None:
        ctx = turn.ctx
        turn.decision = self._sessions.reset(
            turn.key, engine=self._engine.serving_name(), tier=turn.tier, fingerprint=turn.fingerprint,
        )
        turn.context_reset = True
        turn.context_reset_reason = "retry"
        self._drop_raised_model(turn)
        # The new session has seen only this turn's excerpts.
        self._excerpts.restart(turn.key, turn.excerpt_paths)
        prompt, turn.history_read_ok = self._prompt.build_read(ctx, turn.scope, turn.decision)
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
            carry=SessionCarry(self._engine.serving_name()),
            prompt=with_request_header(header, prompt),
            system_prompt=system_prompt, budget_report=budget_report,
            review_knowledge=knowledge, engine_env=self._warm.engine_env(turn),
        )

    def _forget_unrecorded_session(self, turn: _Turn) -> None:
        """Drops a new session whose engine ended before writing it; resuming it fails the next turn too."""
        never_recorded = turn.timing is not None and not turn.timing.transcript
        if never_recorded and not turn.response.ok and not turn.request.resume:
            self._sessions.forget(turn.key, turn.decision.session_id)

    def _settle_session(self, turn: _Turn) -> None:
        """Keeps the session the engine answered on and reruns a silence the turn owes an answer."""
        ctx, key = turn.ctx, turn.key
        response = turn.response
        # Only adopt the engine's session ID after success — resuming from a
        # failed run's session ID would break the next request too.
        engine = response.engine or self._engine.serving_name()
        # A switch inside this turn answered on another engine: the record moves to it.
        moved = switched_to_secondary(self._engine, turn.request.carry.engine, engine)
        expected = turn.decision.session_id
        if moved and response.ok and response.session_id:
            expected = self._sessions.reset(
                key, engine=engine, tier=turn.tier,
                fingerprint=self._session_fingerprint(TurnView.of(turn)),
            ).session_id
            # The new session has seen only this turn's excerpts.
            self._excerpts.restart(key, turn.excerpt_paths)
        if response.session_id and self._sessions.adopt_engine_session(
            key, expected, engine, response.session_id
        ):
            turn.decision = replace(turn.decision, session_id=response.session_id)
            turn.request = replace(turn.request, carry=replace(turn.request.carry, engine=engine))

        if turn.history_read_ok:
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
