"""Handles a request end to end: session resolution, prompt assembly, engine
call, guard corrections, and posting to Slack. Implements
``core.ports.RequestHandler`` so the worker only needs to know ``HandleOutcome``.
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TypeVar

from ..auth.delegation import DelegationRecorder
from ..auth.execution_policy import ExecutionPolicy
from ..auth.policy import turn_tier
from ..auth.principal import Principal, TrustLevel, TurnTier
from ..auth.tools import SKILL_TOOL, ToolPolicy
from ..config.channel import (
    ChannelConfig,
    advisor_enabled,
    airflow_admins,
    channel_is_rich,
    is_channel_operator,
)
from ..config.channel import channel_slug as slug_for
from ..engine.base import (
    CONTEXT_RESET_RAW_KEY,
    MODEL_USAGE_KEY,
    MODEL_USAGE_SESSION_KEY,
    NO_DETAIL,
    TRUNCATED_RAW_KEY,
    Engine,
    EngineRequest,
    EngineResponse,
    FailureDetail,
    ModelUsage,
    model_usage_audit,
)
from ..engine.capability import EngineCapabilities, ExecutionIsolation
from ..engine.runner import EngineInvoker
from ..engine.tool_selection import ToolSelection
from ..guard import pending_ledger as _ledger
from ..guard.base import GuardContext
from ..guard.figurative import OUT_ENV as FIGURATIVE_OUT_ENV
from ..guard.figurative import FigurativeGuard, read_precomputed
from ..guard.finish_review import PLAN_CHECK_ENV, PLAN_OUTPUT_CHECK_ENV, PLAN_OUTPUT_MODES, VERIFY_MAX_BLOCKS_ENV
from ..guard.lineref import BareLineRefGuard, expand_bare_refs
from ..guard.mentions import (
    AddresseeGuard,
    PlainMentionGuard,
    Recipient,
    RecipientResolver,
    leading_recipient_bot,
)
from ..guard.pipeline import GuardPipeline
from ..guard.plan_start import INTAKE_ENV as PLAN_INTAKE_ENV
from ..guard.plan_start import INTAKE_SCHEMA_ENV as PLAN_INTAKE_SCHEMA_ENV
from ..guard.plan_start import REFINE_ENV as PLAN_REFINE_ENV
from ..guard.plan_start import REFINE_MODES as PLAN_REFINE_MODES
from ..guard.plan_start import SOURCES_ENV as PLAN_SOURCES_ENV
from ..guard.plan_start import WORKFLOWS_ENV as PLAN_WORKFLOWS_ENV
from ..guard.plan_steps import SKILLS_ENV as PLAN_SKILLS_ENV
from ..guard.plan_steps import STEPS_ENV as PLAN_STEPS_ENV
from ..guard.plan_steps import scan_skills
from ..guard.pretool.plan_gate import AGENT_DELEGATION_ENV, INTAKE_INJECT_ENV, PLAN_GATE_ENV, intake_view
from ..guard.rewrite import RewriteLossGuard
from ..guard.watch import (
    WatchPromiseGuard,
    cut_untagged_promise,
    format_watch_time,
    watch_due_at,
    watch_next_check_at,
)
from ..observability.audit import IncidentKind
from ..observability.progress import ProgressCoordinator
from ..observability.request_timing import RequestTiming, RequestTimingCalculator
from ..observability.response_archive import ResponseArchive
from ..observability.slow_report import SlowRequestMeta, SlowRequestReporter
from ..prompt.composer import PromptComposer
from ..prompt.retrieval import IndexCache, RetrievalConfig, render_excerpts, retrieve
from ..prompt.sections import (
    TIER_NOTES,
    CompositionContext,
    TurnTierSection,
    flow_applies,
    is_silent,
    silent_reason,
)
from ..reliability.restart import TURN_ID_ENV
from ..reliability.watchjobs import WatchJobPort
from ..reliability.watchresult import WatchResultReader
from ..routing.workflow_router import ThreadContext, route
from ..session.awaiting import AwaitingPort
from ..session.manager import (
    SYSTEM_PROMPT_RESET_REASON,
    THRESHOLD_RESET_REASON,
    SessionDecision,
    SessionManager,
)
from ..session.ports import SessionKey, SessionScope
from ..slack.gate import ResponseGate
from ..slack.generated_images import (
    NOTICE_IMAGE_UPLOAD_FAILED,
    GeneratedImagePoster,
    ImageUpload,
)
from ..slack.late_addendum import LateAddendumChecker, ThreadConsumption, late_addendum_prompt
from ..slack.origin_alive import OriginAliveChecker
from ..slack.tool_post import ToolPostMerger
from ..slack.transcribe import TranscribeFn, transcribe_files
from ..slack.transcript import CurrentMessage
from .channel_kind import is_direct_message_channel
from .context import WATCH_FOLLOWUP_KEY, RequestContext
from .errors import ConfigError, PartialPostError
from .failure_notice import failure_notice
from .handoff_claim import find_handoff_claim, handoff_claim_unbacked
from .intake_ack import IntakeAck
from .markers import (
    is_closing_reply,
    missing_recipient_prompt,
    pick_recipient_tag,
    split_leaked_tags,
    strip_control_tags,
    take_ask_tag,
    take_nowatch_tag,
    take_recipient_tag,
)
from .mcp_routing import encode_servers, select_mcp_servers
from .pipeline_ports import (
    AccessPolicyPort,
    AdvisorEngine,
    AgentTableEngine,
    AuditPort,
    ChannelListing,
    ChannelLookupPort,
    ElapsedFooterPublisher,
    FallbackPair,
    FingerprintComposer,
    KnowledgePathComposer,
    MessageDeleter,
    OpeningInstructionsEngine,
    PublisherPort,
    ReactionPort,
    RequestHeaderComposer,
    StatsFooterPublisher,
    ThreadLedgerPort,
    TranscriptPort,
)
from .ports import HandleOutcome
from .source_state import changed_since_boot
from .unposted_render import (
    NOTICE_UNPOSTED_RENDER,
    rendered_and_posted,
    rendered_without_posting,
    unposted_render_prompt,
)

log = logging.getLogger(__name__)

_RETRIEVAL_SENT_KEYS = 1024

# Set per request, read by the failure path. A ContextVar, not an attribute: the
# worker handles several requests at once on one pipeline instance.
_answer_posted: contextvars.ContextVar[bool] = contextvars.ContextVar("answer_posted", default=False)


def turn_reach(engine: Engine, request: EngineRequest) -> tuple[bool, tuple[str, ...]]:
    """(reads_only, acting tool names) for the tier note.

    From the request, not the tier: codex runs every non-owner turn under a
    read-only sandbox with MCP calls closed (codex._non_owner_reads_only), and
    a READ turn can still carry a scoped user_tools grant such as
    Bash(ops_ctl.sh:*). Skill grants are left out: they run no command
    (codex._is_skill_grant).
    """
    try:
        isolation = engine.capabilities_for(request).execution_isolation
    except Exception:
        # The runner raises the same error on the run itself; the note is not
        # where it surfaces.
        log.warning("권한 등급 고지용 실행 보장을 읽지 못했다", exc_info=True)
        isolation = None
    return _reach_under(request.tools, isolation)


def _reach_under(
    tools: ToolSelection, isolation: ExecutionIsolation | None,
) -> tuple[bool, tuple[str, ...]]:
    if not tools.can_act or isolation is ExecutionIsolation.READONLY_SANDBOX:
        return True, ()
    acting = tuple(
        name for name in tools.names
        if not tools.reads(name) and name != SKILL_TOOL and not name.startswith(f"{SKILL_TOOL}(")
    )
    if tools.names and not acting:
        return True, ()
    return False, acting


def tier_note_retarget(
    principal: Principal, tier: str,
) -> Callable[[EngineRequest, EngineCapabilities], EngineRequest]:
    """Rewrites the tier note for the engine that actually runs the request.

    The note is composed before run() from the engine the switch state points
    at, and the fallback engine is always the other kind, so a mid-turn switch
    or a recovery probe can run one engine on a note written for the other.
    A request carries only two possible notes, read-only or its acting tools,
    so whichever is not the running engine's is replaced by the one that is.
    """
    section = TurnTierSection()

    def note(reach: tuple[bool, tuple[str, ...]]) -> str:
        return section.render(CompositionContext(
            principal=principal, turn_tier=tier,
            turn_reads_only=reach[0], turn_acting_tools=reach[1],
        ))

    def retarget(request: EngineRequest, capabilities: EngineCapabilities) -> EngineRequest:
        if tier not in TIER_NOTES:
            return request
        wanted = _reach_under(request.tools, capabilities.execution_isolation)
        others = {_reach_under(request.tools, None), (True, ())} - {wanted}
        prompt = request.system_prompt
        for other in others:
            prompt = prompt.replace(note(other), note(wanted))
        if prompt == request.system_prompt:
            return request
        return replace(request, system_prompt=prompt)

    return retarget


def _domain_applies(workdir: Path | None, home: Path) -> bool:
    """Whether to append the profile's domain knowledge this turn.

    Domain facts belong to work in a codebase, not to a chat in the bot's
    own home directory.
    """
    if workdir is None:
        return False
    try:
        workdir.resolve().relative_to(home.resolve())
    except ValueError:
        return True
    return False


LAUNCHED_WATCH_DESC = "코드가 발급한 이름으로 띄운 백그라운드 작업"
"""Watch description for work launched without a tag.

Fixed on purpose. The description is interpolated into the check turn's
prompt as an instruction, so putting the request text there would let a
sentence in it become that turn's instruction.
"""


OWNER_TOP_LEVEL_SILENCE_NOTE = (
    "방금 [[침묵]] 으로 끝냈다. 이 채널에서 멘션 없는 최상위 글은 이 봇이 맡는다. "
    "소유자의 최상위 글은 이 봇에게 한 말이다. 다른 봇이나 다른 세션의 일처럼 보여도 넘기지 않는다. "
    "지시, 규칙, 불만이면 원인을 찾아 고치고 이 턴에 결과를 보고한다. "
    "규칙이면 지킬 위치(지침 파일, 코드, 실행 중 작업)에 반영하고 반영한 위치를 쓴다. "
    "이 턴에서 앞서 쓴 텍스트가 있다면 그것은 게시되지 않았다. "
    "필요한 내용이면 지금 최종 답으로 다시 내고, 이미 한 일로 보고하지 않는다. "
    "정말로 답할 내용이 없을 때만 다시 [[침묵]] 을 쓴다."
)


MENTIONED_SILENCE_NOTE = (
    "방금 [[침묵]] 으로 끝냈다. 이 말은 이 봇을 직접 멘션해 한 말이다. "
    "스레드의 앞 대화가 다른 봇과 오간 것이어도 이 말의 수신자는 이 봇이다. "
    "지시면 이 턴에 실행하고 결과를 보고한다. 질문이면 답한다. "
    "이 턴에서 앞서 쓴 텍스트가 있다면 그것은 게시되지 않았다. "
    "필요한 내용이면 지금 최종 답으로 다시 내고, 이미 한 일로 보고하지 않는다. "
    "정말로 답할 내용이 없을 때만 다시 [[침묵]] 을 쓴다."
)


def should_rerun_mentioned_silence(
    body: str, *, from_bot: bool, unaddressed: bool, direct_message: bool,
) -> bool:
    return is_silent(body or "") and not from_bot and not unaddressed and not direct_message


def should_rerun_owner_silence(
    body: str, *, owner: bool, from_bot: bool, ts: str, thread_ts: str, answer_top_level: bool,
) -> bool:
    return (
        is_silent(body or "") and owner and not from_bot
        and bool(ts) and ts == thread_ts and answer_top_level
    )


def _spawn_daemon(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name="post-correct", daemon=True).start()


class RequestPipeline:
    def __init__(
        self,
        *,
        access_policy: AccessPolicyPort,
        transcript_builder: TranscriptPort,
        prompt_composer: PromptComposer,
        session_manager: SessionManager,
        engine: Engine,
        # Not the raw runner — calling EngineRunner.run() directly would skip
        # FallbackEngine.run(), so a usage-limit hit wouldn't trigger the fallback switch.
        invoker: EngineInvoker,
        guard_pipeline: GuardPipeline,
        publisher: PublisherPort,
        audit: AuditPort,
        channels: ChannelLookupPort,
        default_workdir: Path,
        # Lighter work directory for non-owner turns in a light_context channel.
        # None leaves the feature off and every turn uses default_workdir.
        light_workdir: Path | None = None,
        owner_user_id: str = "",
        co_owner_user_ids: frozenset[str] = frozenset(),
        reactions: ReactionPort | None = None,
        name_resolver: Callable[[str], str] = lambda user_id: user_id,
        # For AskerSection's bot-only branch. Looked up only for non-owner
        # askers, since the owner is a person by definition.
        asker_is_bot: Callable[[str], bool] = lambda user_id: False,
        # When True, a reply with no `[[RECIPIENT:...]]` tag gets one tool-less
        # re-ask for the tag alone; still none, and the turn ends silent. The
        # deployment default is on (RuntimeSettings); this component default
        # stays off so a pipeline built without settings publishes rather than
        # goes quiet.
        require_recipient: bool = False,
        # True makes every owner turn end with the elapsed-time line.
        owner_elapsed_footer: bool = False,
        # > 0 turns on the engine planner (guard/plan_start) and its one-time
        # injection (guard/pretool/plan_gate). Set as PLAN_GATE on turns
        # FlowSection applies to; 0 leaves it off.
        plan_gate_responses: int = 0,
        # {workflow id: description} the planner classifies each request into
        # (guard/plan_start, record only). Empty leaves classification off.
        plan_workflows: Mapping[str, str] | None = None,
        # True asks the planner for intake fields too (SCA_PLAN_INTAKE, record only).
        plan_intake: bool = False,
        # "separate" or "combined" refines the request before planning (SCA_PLAN_REFINE).
        plan_refine: str = "",
        plan_intake_inject: bool = False,
        plan_intake_check: bool = False,
        # True asks the planner for ordered steps and writes the step ledger (SCA_PLAN_STEPS).
        plan_steps: bool = False,
        # Where the bot's skills live; scanned per turn for SCA_PLAN_SKILLS.
        plan_skills_dir: Path | None = None,
        plan_intake_schema: int = 1,
        plan_output_check: str = "",
        # (engine name, session id) -> the planner's plan file content or None.
        # Lets the request row carry the classification; None leaves the row
        # without plan_* fields.
        plan_result: Callable[[str, str, Path | None], Mapping[str, Any] | None] | None = None,
        # (engine, session id, cwd the engine ran in) -> plan file path.
        plan_file: Callable[[str, str, Path], Path | None] | None = None,
        # Posts the planner's ack once when the answer is still unfinished
        # intake_ack_after_sec after the request started.
        intake_ack: bool = False,
        intake_ack_after_sec: float = 12.0,
        mention_table: Callable[[], Mapping[str, str]] = dict,
        slow_reporter: SlowRequestReporter | None = None,
        # Splits each request's wall time into named items for its audit row
        # (time_breakdown). None leaves the row without one.
        request_timing: RequestTimingCalculator | None = None,
        # (engine name, session id) -> names of the tools the turn called, None
        # when unreadable. Feeds the audit-only handoff claim check.
        turn_tools: Callable[[str, str], Sequence[str] | None] | None = None,
        # Names people call this bot, and names of other bots. Both come from the
        # profile; the shadow router and the handoff claim check read them.
        call_names: Sequence[str] = (),
        other_bot_names: Sequence[str] = (),
        # (engine name, session id, workdir, turn start epoch) -> subagent names
        # the turn delegated to, None when unreadable. Feeds the stats footer.
        turn_subagents: Callable[[str, str, Path | None, float], Sequence[str] | None] | None = None,
        turn_tool_usage: Callable[
            [str, str, Path | None, float], tuple[Sequence[str], Sequence[str]] | None
        ] | None = None,
        turn_failed_tools: Callable[[str, str, Path | None, float], Sequence[str] | None] | None = None,
        # (engine, session id, workdir, turn start epoch, origin channel, origin
        # ts) -> posts a troubleshoot-channel alert and runs the heal turn for
        # any tool the turn had blocked. None leaves the feature off. Runs in a
        # spawned thread after the answer is up, so it never delays the reply.
        blocked_selfheal: Callable[[str, str, Path | None, float, str, str], None] | None = None,
        command_fail_notify: Callable[[str, str, Path | None, float, str, str], None] | None = None,
        # Seconds from registration to the latest first watch check. None
        # # leaves the next-check line off.
        watch_eta_sec: float | None = None,
        # Optional to avoid an extra Slack lookup where it's not needed.
        participants: Callable[[str, str], tuple[tuple[str, str], ...]] | None = None,
        linked_threads: Callable[[str, str, Sequence[Mapping[str, Any]], bool], str] | None = None,
        # Optional to avoid an extra Slack lookup where it's not needed.
        late_addendum: LateAddendumChecker | None = None,
        # Confirms the question message is still in its thread right before the
        # reply is posted. Optional: without it the reply publishes as before,
        # so a profile with no wiring degrades to "publish anyway".
        origin_alive: OriginAliveChecker | None = None,
        # Writes the final answer over a file message the engine already
        # posted through a tool this turn, instead of a second reply. None
        # posts as before.
        tool_post_merger: ToolPostMerger | None = None,
        # Uploads pictures a codex turn made and never posted. The tool
        # post merger then writes the answer over that file message. None
        # leaves them on disk as before.
        generated_images: GeneratedImagePoster | None = None,
        # Shared with the caller so both the late-addendum check and the queue see
        # the same consumed-messages record.
        consumption: ThreadConsumption | None = None,
        watch_queue: WatchJobPort | None = None,
        # Without this the engine gets an empty tool list, which for the Claude
        # CLI means no tools at all.
        tool_policy: ToolPolicy | None = None,
        # Sets the guarantee this request demands of the engine. Defaulted
        # rather than injected so no assembly path can leave it unset and
        # silently drop enforcement.
        execution_policy: ExecutionPolicy | None = None,
        readable_dirs: tuple[Path, ...] = (),
        # Feeds the learning batch — without it, that batch has nothing to read.
        response_archive: ResponseArchive | None = None,
        # Per-thread question/answer ledger; a new session gets it ahead of the
        # history, which is cut short.
        thread_ledger: ThreadLedgerPort | None = None,
        # Shows which step is running while the engine works. None means no
        # display at all; with one, each channel's `progress` setting decides.
        progress: ProgressCoordinator | None = None,
        now: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        # Injected so a test can state the name instead of matching a uuid.
        new_run_id: Callable[[], str] = lambda: uuid.uuid4().hex[:12],
        # Its own generator: run_id names a result file and is re-minted for the
        # retry, so sharing one source would tie the two lifetimes together.
        new_request_id: Callable[[], str] = lambda: uuid.uuid4().hex[:12],
        watch_results: WatchResultReader,
        # None skips persisting the awaiting-reply state entirely -- the
        # [[ASK]] tag still gets stripped either way, since leaving it in
        # the posted body would expose an internal protocol marker.
        awaiting: AwaitingPort | None = None,
        # Fixed per profile: the apply-request marker path and launchd labels
        # the self-restart guard reads. None leaves the guard pathless.
        restart_env: Mapping[str, str] | None = None,
        # Transcribes voice attachments. Called here rather than at intake: on the
        # socket handler thread it would hold up the intake mark and later events.
        # None carries a failure reason on the attachment instead.
        transcriber: TranscribeFn | None = None,
        # Writes the ts of an owner-turn reply addressed to a bot into the
        # delegation ledger that bot reads. None: this bot never delegates.
        delegation_recorder: DelegationRecorder | None = None,
        # settings.mcp_routing. None selects nothing, leaving every MCP server on.
        mcp_routing: Mapping[str, Any] | None = None,
        # settings.turn_token_warn. Logs a warning once this turn's token total reaches
        # it; 0 or less turns it off. The answer is never blocked.
        turn_token_warn: int = 0,
        # settings.figurative_after_post: the figurative check runs after the
        # post and fixes the message in place. None keeps it in the guards.
        post_corrector: FigurativeGuard | None = None,
        # Runs the after-post correction. Injected so a test runs it inline.
        spawn: Callable[[Callable[[], None]], None] | None = None,
        # settings.figurative_in_stop_hook: per-turn env that has the Stop hook
        # run the figurative corrector beside verify (guard/figurative.
        # Precompute). Returns {} for a turn the check does not apply to.
        figurative_env: Callable[[ChannelConfig | None], Mapping[str, str]] | None = None,
        # settings.pending_ledger. False drops the cross-turn ledger chain from
        # this bot's turns (guard/pending_ledger); the same-turn blocks stay.
        pending_ledger: bool = True,
        # Read every turn, so the retrieval block can be switched off without a
        # restart. None never retrieves.
        retrieval_config: Callable[[], RetrievalConfig] | None = None,
    ) -> None:
        self._retrieval_config = retrieval_config
        self._retrieval_index = IndexCache()
        self._retrieval_sent: dict[tuple[str, str], set[str]] = {}
        self._retrieval_lock = threading.Lock()
        self._post_corrector = post_corrector
        self._figurative_env = figurative_env
        self._pending_ledger = pending_ledger
        self._spawn = spawn or _spawn_daemon
        self._mcp_routing = mcp_routing
        self._turn_token_warn = turn_token_warn
        self._access = access_policy
        self._transcript = transcript_builder
        self._composer = prompt_composer
        self._sessions = session_manager
        self._engine = engine
        self._invoker = invoker
        self._guards = guard_pipeline
        self._publisher = publisher
        self._audit = audit
        self._channels = channels
        self._default_workdir = default_workdir
        self._light_workdir = light_workdir
        self._new_run_id = new_run_id
        self._new_request_id = new_request_id
        self._watch_results = watch_results
        self._owner_user_id = owner_user_id
        # Anything that must reach the primary owner alone, such as the owner's Slack
        # session, keeps using _owner_user_id.
        self._owner_ids = frozenset(
            u for u in (owner_user_id, *co_owner_user_ids) if u
        )
        self._reactions = reactions
        self._name_resolver = name_resolver
        self._asker_is_bot = asker_is_bot
        self._require_recipient = require_recipient
        self._owner_elapsed_footer = owner_elapsed_footer
        self._plan_gate_responses = plan_gate_responses
        self._plan_workflows = dict(plan_workflows or {})
        self._plan_intake = plan_intake
        self._plan_refine = plan_refine
        self._plan_intake_inject = plan_intake_inject
        self._plan_steps = plan_steps
        self._plan_skills_dir = plan_skills_dir
        self._plan_intake_check = plan_intake_check
        self._plan_intake_schema = plan_intake_schema
        self._plan_output_check = plan_output_check
        self._plan_result = plan_result
        self._plan_file = plan_file
        self._intake_ack = intake_ack
        self._intake_ack_after_sec = intake_ack_after_sec
        self._intake_ack_poll_sec = 1.0
        # Reuses asker_is_bot as the is-bot oracle: resolving a RECIPIENT tag
        # needs the same "is this user a bot" lookup for the ASKER→BOT fold and
        # for validating a BOT:id. Forces the leading mention for bot recipients
        # and drops a wrong leading bot-mention from owner/asker replies.
        self._recipient_resolver = RecipientResolver(asker_is_bot)
        self._mention_table = mention_table
        self._slow_reporter = slow_reporter
        self._request_timing = request_timing
        self._turn_tools = turn_tools
        self._call_names = tuple(call_names)
        self._other_bot_names = tuple(other_bot_names)
        self._turn_subagents = turn_subagents
        self._turn_tool_usage = turn_tool_usage
        self._turn_failed_tools = turn_failed_tools
        self._blocked_selfheal = blocked_selfheal
        self._command_fail_notify = command_fail_notify
        self._watch_eta_sec = watch_eta_sec
        self._participants = participants
        self._linked_threads = linked_threads
        self._late_addendum = late_addendum
        self._origin_alive = origin_alive
        self._delegation_recorder = delegation_recorder
        self._tool_post_merger = tool_post_merger
        self._generated_images = generated_images
        self._consumption = consumption
        self._watch_queue = watch_queue
        self._tool_policy = tool_policy
        self._execution_policy = execution_policy or ExecutionPolicy()
        self._readable_dirs = readable_dirs
        self._response_archive = response_archive
        self._thread_ledger = thread_ledger
        self._progress = progress
        self._now = now
        self._monotonic = monotonic
        self._awaiting = awaiting
        self._restart_env = dict(restart_env or {})
        self._transcriber = transcriber
        self._gate = ResponseGate()

    def handle(self, ctx: RequestContext) -> HandleOutcome:
        try:
            return self._handle(ctx)
        except Exception as exc:
            failure = str(exc) or exc.__class__.__name__
            # With the reason string alone there is no way to tell where it
            # came from.
            log.exception("요청 처리 실패 : %s %s", ctx.channel, ctx.ts)
            self._record_best_effort(ctx, failure)
            self._post_failure_notice(ctx, exc)
            return HandleOutcome(ok=False, failure=failure)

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
        ctx, decision, response = turn.ctx, turn.decision, turn.response
        config = self._channels.get(ctx.channel)
        try:
            self._slow_reporter.maybe_report(
                SlowRequestMeta(
                    elapsed_wall=turn.elapsed,
                    mono_elapsed=turn.mono_elapsed,
                    # Session records accumulate events across requests; without this,
                    # the breakdown covers the whole session, not just this request.
                    started=turn.start,
                    model=turn.model,
                    model_actual=response.model_actual,
                    effort=turn.effort,
                    num_turns=response.turns,
                    reason=response.failure_reason,
                    # The engine's own session ID when it returned one: Codex
                    # rollout files are named by the thread ID the CLI picked,
                    # so the provisional ID would find no transcript at all on
                    # the first request of a thread.
                    session_id=response.session_id or decision.session_id or "",
                    resume=decision.resume,
                    engine=response.engine,
                    channel=ctx.channel,
                    channel_name=config.name if config else ctx.channel,
                    text=ctx.text,
                    usage=response.usage,
                )
            )
        except Exception:
            log.exception("느린 요청 보고에 실패했다")

    @property
    def audit(self) -> AuditPort:
        return self._audit

    @property
    def tool_policy(self) -> ToolPolicy | None:
        return self._tool_policy

    @property
    def readable_dirs(self) -> tuple[Path, ...]:
        return self._readable_dirs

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

    def _restricted_bot(self, principal: Principal, from_bot: bool) -> bool:
        """Whether this asker is a bot held to the bot tier.

        A controller bot (profile controller_user_ids) is treated like an
        ordinary user of the channel: the same operators list, "*" included,
        the same tools and tier a person gets there. Only other bots stay on
        the read-only bot tier.
        A delegated turn is decided before this and keeps its own tier.
        """
        if principal.trust is TrustLevel.OWNER or principal.is_controller:
            return False
        return bool(from_bot or self._asker_is_bot(principal.user_id))

    def _tools(
        self, principal: Principal, prompt: str, config: ChannelConfig | None,
        *, from_bot: bool = False,
    ) -> ToolSelection:
        if self._tool_policy is None:
            return ToolSelection.unrestricted()
        # The bot check only matters off the owner path: operators never
        # names a bot. The event's bot_id decides first; the users_info lookup
        # reads a failed call as "a person", so it only adds a bot the event
        # did not mark.
        is_bot = self._restricted_bot(principal, from_bot)
        return ToolSelection.from_names(
            self._tool_policy.tool_list_for(
                principal, prompt=prompt, skills_enabled=bool(config and config.skills),
                asker_is_bot=is_bot,
            ),
            lookups=self._tool_policy.lookups_for(principal, asker_is_bot=is_bot),
        )

    def _intake_ack_watcher(
        self, ctx: RequestContext, config: ChannelConfig | None, tier: str, *, start: float,
        post: Callable[[str], object], plan_path: Callable[[], Path | None],
        sources: Sequence[str] = (),
    ) -> IntakeAck | None:
        """The ack watcher for this request, or None when it does not apply."""
        if (
            not self._intake_ack or not self._plan_intake or self._plan_file is None
            or (config is not None and not config.intake_ack)
            or not self._plan_gate_env(tier, config)
        ):
            return None
        checker = self._origin_alive
        return IntakeAck(
            resolve_plan=plan_path, post=post, after_sec=self._intake_ack_after_sec, start=start,
            now=self._now, poll_sec=self._intake_ack_poll_sec, sources=sources,
            alive=(lambda: checker.alive(ctx.channel, ctx.ts)) if checker is not None else None,
        )

    def _retract_ack(self, turn: _Turn) -> int:
        """Deletes the intake ack when the question is gone; returns how many.

        A deleted question leaves no reply, so the ack must not stay behind as
        a lone message with nothing to answer.
        """
        ack = turn.ack
        publisher = self._publisher
        if ack is None or not isinstance(publisher, MessageDeleter) or not ack.posted_ts:
            return 0
        return ack.retract(lambda ts: publisher.delete(turn.ctx.channel, ts))

    def _progress_session(self, ctx: RequestContext, log_path: Path | None) -> AbstractContextManager[None]:
        """The progress display for this request, or a pass-through when it has none."""
        if self._progress is None or log_path is None:
            return nullcontext()
        return self._progress.session(ctx.channel, ctx.thread_ts, ctx.user, log_path)

    def _handle(self, ctx: RequestContext) -> HandleOutcome:
        _answer_posted.set(False)
        turn = self._prepare(ctx)
        self._run_engine(turn)
        if not turn.response.ok:
            return self._finish_failed(turn)
        self._settle_session(turn)
        if is_silent(turn.response.body):
            # A silent answer still owes the picture the turn made.
            self._upload_generated_images(turn.ctx, turn.start, [turn.response], turn.flat)
            return self._finish_silent(turn, silent_reason(turn.response.body))
        draft = self._postprocess(turn)
        if draft is None:
            # Neither the body nor a notice goes out: the body has no settled
            # recipient, and a notice on a turn the model meant to keep quiet
            # is noise of its own. The silent outcome still
            # marks the request done, so catch-up doesn't re-run it.
            return self._finish_silent(turn)
        return self._publish(turn, draft)

    def _prepare(self, ctx: RequestContext) -> _Turn:
        """Works out who asks, where the turn runs and the finished engine request."""
        start = self._now()
        mono_start = self._monotonic()
        self._mark_processing(ctx)
        # Transcribed after the processing mark is on, so progress stays visible
        # while it runs.
        if ctx.files:
            ctx = replace(ctx, files=transcribe_files(ctx.files, self._transcriber))

        principal = self._access.principal_for(ctx.channel, ctx.user, ctx.ts)
        model = self._access.model_for(principal)
        effort = self._access.effort_for(principal, ctx.text)

        config = self._channels.get(ctx.channel)
        light_turn = self._light_workdir_for(config, principal)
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
        if is_direct_message_channel(ctx.channel):
            scope = SessionScope.CHANNEL.value
        else:
            scope = config.session_scope if config else SessionScope.THREAD.value

        # Worked out once: the note tells the model which tier it runs as and
        # the audit row keeps the same value, so the dashboard reads what the
        # turn ran as rather than re-deriving it from a config that may have
        # changed since.
        tier = turn_tier(
            principal, config,
            full_authority=self._access.is_full_authority(principal),
            delegated=principal.delegated,
            is_bot=self._restricted_bot(principal, ctx.from_bot),
        ).value

        # Worked out before the instruction fingerprint: whether this turn can
        # delegate to Agent is part of the instructions it is told.
        tools = self._tools(principal, ctx.text, config, from_bot=ctx.from_bot)
        delegation = self._can_delegate(tools)

        key = self._session_key(ctx, scope)
        # The tier decides resumption too: a resumed session keeps the
        # instructions of the turn that opened it, so a delegated, bot or
        # non-owner turn must not pick up an owner's session (session/manager.py).
        # The instruction text decides it too, for the same reason: a prompt
        # file edited after the session opened never reaches a resumed turn.
        # Only on an engine that keeps the opening instructions (claude);
        # codex and gemini re-send this turn's on resume, and comparing there
        # would only cost the prompt cache.
        engine = self._engine
        fingerprint = (
            self._instruction_fingerprint(
                ctx, principal, channel_mode, channel_slug, rich, chat_level, tier=tier,
                delegation=delegation,
            )
            if not isinstance(engine, OpeningInstructionsEngine) or engine.resumes_with_opening_instructions()
            else ""
        )
        decision = self._sessions.resolve(
            key, engine=self._engine.name, tier=tier, fingerprint=fingerprint,
        )

        # Minted before the turn so the prompt can name the exact result file.
        # Leaving the name to the engine lets two watches share one file, and
        # then the check turn has no file to look at.
        run_id = self._new_run_id()
        # Separate from run_id, which names a result file and is re-minted for
        # the retry. This one has to survive the retry and the fallback so the
        # audit can group one request's attempts.
        request_id = self._new_request_id()

        prompt = self._build_prompt(ctx, scope, decision)
        if decision.reset_reason == THRESHOLD_RESET_REASON:
            # The new session re-read the thread from the start (_build_prompt rebuilt
            # the whole transcript).
            prompt = f"{_THRESHOLD_RESET_NOTE}\n\n{prompt}"
        elif decision.reset_reason == SYSTEM_PROMPT_RESET_REASON:
            prompt = f"{_SYSTEM_PROMPT_RESET_NOTE}\n\n{prompt}"
        # A resumed turn keeps the servers its session attached earlier
        # (core/mcp_routing.py).
        mcp_selection = select_mcp_servers(
            self._mcp_routing, ctx.text, decision.mcp_servers if decision.resume else "",
        )

        progress_log = (
            self._progress.log_path_for(config, ctx.channel, ctx.ts)
            if self._progress is not None else None
        )
        request = EngineRequest(
            prompt=prompt,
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
            # Opaque to the engine layer: forwarded only so an MCP server whose
            # turn_env names a `channel` key gets this turn's channel as env,
            # and one naming `turn_id` gets this turn's key for its audit row.
            turn_context={"channel": ctx.channel, "turn_id": f"{ctx.channel}:{ctx.ts}"},
            engine_env={
                # Owner turns only: knowing the marker path is what lets a
                # turn ask for a restart, so another grade or a delegated turn
                # never gets it.
                **(
                    self._restart_env
                    if principal.trust is TrustLevel.OWNER and not principal.delegated
                    else {}
                ),
                **self._engine_env(
                    ctx.channel, config, tier,
                    advisor_active=self._advisor_active(ctx, principal, config, delegation),
                ),
                **self._plan_gate_env(tier, config, tools),
                **self._delegation_env(tools),
                **self._verify_cap_env(tier),
                **(self._figurative_env(config) if self._figurative_env is not None else {}),
                # The marker's second line, so the worker can tell the turn
                # that asked for a restart (reliability/restart.py).
                TURN_ID_ENV: f"{ctx.channel}:{ctx.ts}",
            },
        )
        # Counted rather than derived: the reset is the only trace a broken
        # resume leaves, and without it nothing can say how often context is
        # lost.
        context_reset = decision.reset_reason in (THRESHOLD_RESET_REASON, SYSTEM_PROMPT_RESET_REASON)
        excerpts, excerpt_paths, retrieval_audit = self._excerpts_for(
            ctx, principal, tier, key, decision, channel_mode, channel_slug, rich, chat_level,
            delegation,
        )
        turn = _Turn(
            excerpts=excerpts, excerpt_paths=excerpt_paths, retrieval_audit=retrieval_audit,
            ctx=ctx, start=start, mono_start=mono_start, principal=principal,
            model=model, effort=effort, config=config, workdir=workdir, rich=rich,
            flat=bool(config and config.flat_reply),
            broadcast=bool(config and config.broadcast_reply),
            channel_mode=channel_mode, channel_slug=channel_slug, chat_level=chat_level,
            scope=scope, tier=tier, tools=tools, delegation=delegation, key=key,
            fingerprint=fingerprint, decision=decision, run_id=run_id,
            mcp_selection=mcp_selection, progress_log=progress_log, request=request,
            reach=turn_reach(self._engine, request),
            context_reset=context_reset,
            context_reset_reason=decision.reset_reason if context_reset else "",
        )
        system_prompt, budget_report, header, knowledge = self._compose_system_prompt(turn)
        turn.request = replace(
            request, prompt=_with_request_header(header, prompt),
            system_prompt=system_prompt, budget_report=budget_report,
            review_knowledge=knowledge,
            retarget=tier_note_retarget(principal, tier),
        )
        return turn

    def _run_engine(self, turn: _Turn) -> None:
        """Runs the engine, once more on a fresh session when the resumed one broke."""
        ctx = turn.ctx
        # Covers the retry too: a new-session retry is the same wait for the
        # person watching, and closing the display between the two attempts
        # would read as the request having finished.
        turn.ack = self._intake_ack_watcher(
            ctx, turn.config, turn.tier, start=turn.start, sources=self._turn_plan_sources(turn.tools),
            post=lambda text: self._publisher.post_receipt(
                ctx.channel, ctx.thread_ts, text, turn.rich, flat=turn.flat,
            ),
            plan_path=lambda: (
                self._plan_file(self._engine.serving_name(), turn.request.session_id or "", turn.workdir)
                if self._plan_file is not None and turn.request.session_id else None
            ),
        )
        with self._progress_session(ctx, turn.progress_log), turn.ack or nullcontext():
            self._invoke(turn)
            if not turn.response.ok and self._sessions.should_retry_with_new_session(
                turn.response.failure_reason or ""
            ):
                self._retry_on_new_session(turn)
                self._invoke(turn)

        turn.elapsed = self._now() - turn.start
        turn.mono_elapsed = self._monotonic() - turn.mono_start
        # Called once here, before branching into success/failure/silent — calling
        # it in each branch would report the same request multiple times.
        self._report_if_slow(turn)
        turn.timing = self._time_breakdown(turn)
        turn.calls = [turn.response]

    def _invoke(self, turn: _Turn) -> None:
        # Bracketing each engine call lets the audit row tell bot-side
        # preparation from engine startup. The retry overwrites both, so a
        # failed first attempt is booked as pre-engine time.
        turn.engine_start = self._timing_stamp()
        turn.response = self._invoker.invoke(turn.request)
        turn.engine_end = self._timing_stamp()

    def _retry_on_new_session(self, turn: _Turn) -> None:
        ctx = turn.ctx
        turn.decision = self._sessions.reset(
            turn.key, engine=self._engine.name, tier=turn.tier, fingerprint=turn.fingerprint,
        )
        turn.context_reset = True
        turn.context_reset_reason = "retry"
        # The new session has seen only this turn's excerpts.
        with self._retrieval_lock:
            self._retrieval_sent[(turn.key.scope, turn.key.key)] = set(turn.excerpt_paths)
        prompt = self._build_prompt(ctx, turn.scope, turn.decision)
        # A fresh name: the first attempt may already have launched the
        # background command, and reusing the name puts two processes
        # on one result file.
        turn.earlier_run_id = turn.run_id
        turn.run_id = self._new_run_id()
        # The new session never saw the first attempt, and the thread
        # transcript holds nothing of it either since it never posted.
        # Without this note the retry starts the same work again: a dag
        # trigger runs twice.
        earlier_note = self._earlier_launch_note(turn.earlier_run_id)
        if earlier_note:
            prompt = f"{prompt}\n\n{earlier_note}"
        # The tier and delegation go again: without them the retry loses
        # the note and the delegation section the first attempt had.
        system_prompt, budget_report, header, knowledge = self._compose_system_prompt(turn)
        turn.request = replace(
            turn.request, session_id=turn.decision.session_id, resume=False,
            prompt=_with_request_header(header, prompt),
            system_prompt=system_prompt, budget_report=budget_report,
            review_knowledge=knowledge,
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
        # A failed turn spends tokens too: gemini and codex both fill usage on
        # their failure responses.
        self._record(turn, failure=failure, failure_detail=response.failure_detail)
        return HandleOutcome(ok=False, failure=failure)

    def _finish_silent(self, turn: _Turn, reason: str = "") -> HandleOutcome:
        self._record(turn)
        self._audit.record(IncidentKind.SILENT.value, channel=turn.ctx.channel, thread_ts=turn.ctx.thread_ts)
        return HandleOutcome(ok=True, silent=True, silent_reason=reason)

    def _settle_session(self, turn: _Turn) -> None:
        """Keeps the session the engine answered on and reruns a silence the turn owes an answer."""
        ctx, key = turn.ctx, turn.key
        response = turn.response
        # Only adopt the engine's session ID after success — resuming from a
        # failed run's session ID would break the next request too.
        if response.session_id and self._sessions.adopt_engine_session(
            key, turn.decision.session_id, self._engine.name, response.session_id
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

        response = self._rerun_owner_top_level_silence(ctx, turn.principal, turn.request, turn.decision, response)
        turn.response = self._rerun_mentioned_silence(ctx, turn.request, turn.decision, response)
        turn.calls = [turn.response]

    def _postprocess(self, turn: _Turn) -> _Draft | None:
        """Guards and control tags over the answer. None when it has no settled recipient."""
        ctx = turn.ctx
        body, previous_body = self._absorb_late_addendum(
            ctx, turn.scope, turn.decision, turn.request, turn.response, turn.calls,
            turn,
        )
        body, watch_desc, watch_due_raw = self._apply_guards(
            body, ctx, turn.principal, turn.request, turn.decision, previous_body, turn.calls,
        )
        closing = is_closing_reply(body)
        if closing:
            body, watch_desc = self._drop_closing_conflicts(body, watch_desc, ctx)
        body = self._apply_ask_tag(body, ctx, closing=closing)
        # The model ends a reply that needs no watch with `[[NOWATCH]]`; it is a
        # signal, not content. Strip it here, after guards and the ask tag, so
        # it never reaches the channel in any render path.
        body, had_nowatch = take_nowatch_tag(body)
        # Resolve the trailing `[[RECIPIENT:...]]` tag before the generic
        # marker strip: a bot recipient gets its leading mention forced here,
        # and with enforcement on a missing tag withholds the body entirely so
        # the owner never relays an answer to the wrong party. Runs
        # after ASK/NOWATCH are taken so the tag the resolver sees is trailing.
        body, blocked_recipient, recipient = self._resolve_recipient(body, ctx)
        if blocked_recipient:
            body, blocked_recipient, recipient = self._retry_recipient_tag(
                body, ctx, turn.request, turn.decision, turn.response, turn.calls,
            )
        if (blocked_recipient and ctx.user in self._owner_ids and not ctx.from_bot
                and take_recipient_tag(body)[0].strip()):
            # On an owner turn the asker is the owner, so ASKER can't reach a
            # wrong party; publish to the owner rather than drop the body.
            held, _ = take_recipient_tag(body)
            body, blocked_recipient, recipient = self._resolve_recipient(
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
            closing=closing, had_nowatch=had_nowatch, recipient=recipient,
        )

    def _publish(self, turn: _Turn, draft: _Draft) -> HandleOutcome:
        """Renders the answer for Slack, posts it and books what follows from it."""
        ctx = turn.ctx
        body = self._strip_publish_markers(draft.body, ctx)
        # After the markers are taken: the notice must not sit between the body
        # and a trailing tag the strip reads from the end.
        body = self._recover_unposted_render(body, ctx, turn.request, turn.decision, turn.calls)
        body, image_ts = self._post_generated_images(body, ctx, turn.start, turn.calls, turn.flat)
        footer_config = self._channels.get(ctx.channel)

        # One value feeds both the ETA line and the stored report_due_at.
        next_check_at = (
            watch_next_check_at(watch_due_at(draft.watch_due_raw), self._now(), self._watch_eta_sec)
            if self._watch_eta_sec is not None else None
        )
        body = self._with_watch_eta(
            body, draft.closing, draft.watch_desc, turn.run_id, turn.earlier_run_id,
            draft.watch_due_raw, next_check_at,
        )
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
        if self._origin_gone(ctx):
            self._audit.record(
                IncidentKind.ORIGIN_DELETED.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, snippet=body[:300],
                ack_retracted=self._retract_ack(turn),
            )
            self._record(turn)
            return HandleOutcome(ok=True)

        delivery = self._deliver(turn, body, image_ts)
        # An answer Slack never took would read as said in the next turn's
        # ledger and as training material in the archive.
        if delivery.posted:
            _answer_posted.set(True)
            self._archive_response(ctx, body, turn.response, turn.elapsed)
            self._append_ledger(ctx, delivery.body)
        self._audit_handoff_claim(ctx, unfootered_body, turn.response, turn.decision)
        self._record_delegation(ctx, turn.principal, draft.recipient, delivery.parts, delivery.body)
        if delivery.body == body:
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
        watching = self._follow_up(turn, draft, next_check_at)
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
        return HandleOutcome(ok=True, posted_ts=delivery.ts, watching=watching)

    def _with_footer(self, turn: _Turn, footer_config: ChannelConfig | None, text: str) -> str:
        # # Waiting time runs from the request message to the post; timing only the
        # # engine would omit queue wait and review/rewrite time.
        publisher = self._publisher
        response = turn.response
        shown_model = self._footer_model(turn.model, response)
        model_footer = footer_config is None or footer_config.model_footer
        if (
            model_footer and footer_config is not None and footer_config.stats_footer
            and isinstance(publisher, StatsFooterPublisher)
        ):
            # The stats footer already carries the elapsed line.
            extra: dict[str, Any] = {}
            subagents = self._footer_subagents(response, turn.decision, turn.workdir, turn.start)
            if subagents is not None:
                extra["subagents"] = subagents
            usage_names = self._footer_tool_usage(response, turn.decision, turn.workdir, turn.start)
            if usage_names is not None:
                extra["tools_used"], extra["tools_blocked"] = usage_names
            failed_names = self._footer_failed_tools(response, turn.decision, turn.workdir, turn.start)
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
        if self._tool_post_merger is not None and not turn.flat:
            if image_ts:
                # The upload just ran; the thread may not list its message yet.
                posted_ts = self._tool_post_merger.merge(
                    ctx.channel, ctx.thread_ts, turn.start, body, turn.rich, target_ts=image_ts,
                ) or ""
            else:
                posted_ts = self._tool_post_merger.merge(
                    ctx.channel, ctx.thread_ts, turn.start, body, turn.rich,
                ) or ""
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

    def _follow_up(self, turn: _Turn, draft: _Draft, next_check_at: float | None) -> bool:
        """Closes the thread or registers its watch; whether a watch is now running."""
        ctx = turn.ctx
        watch_desc = draft.watch_desc
        watch_run_id = self._watch_run_id(turn.run_id, turn.earlier_run_id)
        if draft.closing:
            self._close_thread(ctx)
        else:
            watch_desc = watch_desc or self._watch_desc_for_launched(turn.workdir, watch_run_id)
        watching = bool(watch_desc) and self._register_watch(
            ctx, turn.principal, watch_desc, turn.workdir, watch_run_id, watch_due_at(draft.watch_due_raw),
            None if draft.closing else next_check_at,
        )
        # Records how this reply landed on the watch question, so the NOWATCH verdict
        # rate can be aggregated.
        self._audit.record(
            IncidentKind.WATCH_VERDICT.value, channel=ctx.channel, thread_ts=ctx.thread_ts,
            verdict="watch" if watching else ("nowatch" if draft.had_nowatch else "missing"),
        )
        return watching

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

    def _ledger_prefix(self, ctx: RequestContext) -> str:
        if self._thread_ledger is None:
            return ""
        try:
            return self._thread_ledger.render(ctx.channel, ctx.thread_ts)
        except Exception:
            log.warning("스레드 장부 읽기에 실패했다", exc_info=True)
            return ""

    def _session_key(self, ctx: RequestContext, scope: str) -> SessionKey:
        key_value = ctx.channel if scope == SessionScope.CHANNEL else f"{ctx.channel}:{ctx.thread_ts}"
        return SessionKey(scope=scope, key=key_value)

    def _build_prompt(self, ctx: RequestContext, scope: str, decision: SessionDecision) -> str:
        if decision.resume:
            transcript = self._transcript.thread_transcript(
                ctx.channel, ctx.thread_ts, ctx.ts, scope=scope, after_ts=decision.after_ts,
                # The session already holds its own replies (TranscriptBuilder.thread_transcript).
                exclude_self=True,
            )
        else:
            transcript = self._transcript.thread_transcript(
                ctx.channel, ctx.thread_ts, ctx.ts, scope=scope,
            )
            # The history above is length-capped; the ledger keeps the early steps.
            if scope == SessionScope.THREAD:
                ledger = self._ledger_prefix(ctx)
                if ledger:
                    transcript = f"{ledger}\n\n{transcript}"
        # The body keeps Slack's <@ID> markup, as past transcript lines do;
        # who was called goes in the bracketed head (CalledNames). A body with
        # names put in makes the model copy the bare name into its reply,
        # which neither links nor notifies.
        body = ctx.text
        note = self._linked_thread_note(ctx)
        if note:
            body = f"{body}\n\n{note}"
        # The head goes on inside with_history, from ts and user -- a caller
        # cannot hand over a bare body and leave the speaker unstated.
        return self._transcript.with_history(
            transcript,
            CurrentMessage(
                ts=ctx.ts, user=ctx.user,
                raw_text=str((ctx.extra or {}).get("raw_text") or ctx.text), body=body,
            ),
        )

    def _light_workdir_for(
        self, config: ChannelConfig | None, principal: Principal
    ) -> Path | None:
        """The lighter work directory this turn should use, or None for the full
        one. A light_context channel routes non-owner turns to it; the owner
        always gets the full directory. None when the channel isn't
        light_context, the asker is the owner, or no light_workdir is
        configured — so the feature stays inert until an org sets the path."""
        if config and config.light_context and principal.trust is not TrustLevel.OWNER:
            return self._light_workdir
        return None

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
                ctx.text, ctx.channel, ctx.unfurl_attachments, as_owner
            )
        except Exception as exc:  # noqa: BLE001 — a lookup failure must not block the reply, just omit this from the prompt
            log.warning("링크된 스레드를 읽지 못했다 : %s", exc)
            return ""

    def _excerpts_for(
        self,
        ctx: RequestContext,
        principal: Principal,
        tier: str,
        key: SessionKey,
        decision: SessionDecision,
        channel_mode: str,
        channel_slug: str,
        rich: bool,
        chat_level: str,
        delegation: bool,
    ) -> tuple[str, tuple[str, ...], dict[str, Any]]:
        """Retrieval excerpts for the request header, worked out once per turn.

        Only an OWNER_TRUSTED turn searches. The query is this request's text
        alone. Paths the system prompt already carries, and paths an earlier
        turn of the same resumed session carried, are left out. The audit
        fields hold sizes and counts, never text.
        """
        if self._retrieval_config is None or tier != TurnTier.OWNER_TRUSTED.value:
            return "", (), {}
        try:
            config = self._retrieval_config()
        except Exception:  # a broken setting must not stop the reply
            log.warning("검색 설정을 읽지 못해 이번 턴은 검색하지 않는다", exc_info=True)
            return "", (), {}
        if not config.enabled or config.max_bytes <= 0:
            return "", (), {}
        sent_key = (key.scope, key.key)
        started = self._monotonic()
        try:
            excluded: set[str] = set()
            if isinstance(self._composer, KnowledgePathComposer):
                excluded.update(self._composer.knowledge_paths(self._composition_context(
                    ctx, principal, channel_mode, channel_slug, rich, chat_level,
                    tier=tier, delegation=delegation, request_header=True, stable=True,
                )))
            with self._retrieval_lock:
                if not decision.resume:
                    self._retrieval_sent.pop(sent_key, None)
                excluded.update(self._retrieval_sent.get(sent_key, ()))
            found = retrieve(
                ctx.text, config, owner_turn=True, index_cache=self._retrieval_index,
                excluded_paths=excluded,
            )
        except Exception:  # retrieval is optional context, never a reason to fail the turn
            log.warning("검색에 실패해 이번 턴은 발췌 없이 진행한다", exc_info=True)
            return "", (), {"retrieval_count": 0, "retrieval_error": True}
        text = render_excerpts(found)
        paths = tuple(ex.path for ex in found)
        with self._retrieval_lock:
            if paths:
                self._retrieval_sent.setdefault(sent_key, set()).update(paths)
            while len(self._retrieval_sent) > _RETRIEVAL_SENT_KEYS:
                del self._retrieval_sent[next(iter(self._retrieval_sent))]
        audit = {
            "retrieval_count": len(found),
            "retrieval_excerpt_bytes": len(text.encode("utf-8")),
            "retrieval_ms": int((self._monotonic() - started) * 1000),
            "retrieval_read_failures": self._retrieval_index.read_failures,
        }
        return text, paths, audit

    def _compose_system_prompt(self, turn: _Turn) -> tuple[str, dict[str, Any], str, str]:
        """System prompt, its budget report, the user-prompt header, and the
        knowledge text the prompt carried (for the Stop hook's verify,
        EngineRequest.review_knowledge; "" from a composer whose report has
        none).

        The header carries the per-request values (thread coordinates, watch
        run id, attachments) when the composer can build one. It goes on the
        user prompt of every turn, resumed or not: claude --resume ignores
        --append-system-prompt, so these values in the system prompt stay
        the first turn's, and they make every new thread's prompt prefix
        differ for the prompt cache. A composer without
        request_header (a test double, a plugin) keeps them in the system
        prompt as before and the header is "".
        """
        composer = self._composer
        with_header = isinstance(composer, RequestHeaderComposer)
        composition_ctx = self._composition_context(
            turn.ctx, turn.principal, turn.channel_mode, turn.channel_slug, turn.rich, turn.chat_level,
            turn.run_id, tier=turn.tier, reach=turn.reach, delegation=turn.delegation,
            request_header=with_header, excerpts=turn.excerpts if with_header else "",
        )
        text, report = composer.compose_with_report(composition_ctx)
        header = composer.request_header(composition_ctx) if isinstance(composer, RequestHeaderComposer) else ""
        return text, {**report.as_audit_dict(), **turn.retrieval_audit}, header, report.knowledge_text

    def _instruction_fingerprint(
        self,
        ctx: RequestContext,
        principal: Principal,
        channel_mode: str,
        channel_slug: str,
        rich: bool,
        chat_level: str,
        *,
        tier: str,
        delegation: bool = False,
    ) -> str:
        """The composer's fingerprint of this turn's instructions, for the
        session decision (SystemPromptComposer.instruction_fingerprint). ""
        when the composer has none (a test double, a plugin) or it fails:
        SessionManager then resumes as before, and the real composition
        later in the turn raises the same error where it is reported.
        """
        composer = self._composer
        if not isinstance(composer, FingerprintComposer):
            return ""
        try:
            value = composer.instruction_fingerprint(self._composition_context(
                ctx, principal, channel_mode, channel_slug, rich, chat_level,
                tier=tier, delegation=delegation, request_header=True, stable=True,
            ))
        except Exception:  # with no fingerprint, only the comparison is skipped
            log.warning("시스템 지침 지문을 만들지 못했다", exc_info=True)
            return ""
        return value if isinstance(value, str) else ""

    def _composition_context(
        self,
        ctx: RequestContext,
        principal: Principal,
        channel_mode: str,
        channel_slug: str,
        rich: bool,
        chat_level: str,
        run_id: str = "",
        *,
        tier: str = "",
        reach: tuple[bool, tuple[str, ...]] = (False, ()),
        delegation: bool = False,
        request_header: bool = False,
        stable: bool = False,
        excerpts: str = "",
    ) -> CompositionContext:
        """`stable` skips the lookups whose values the fingerprint drops
        anyway (who is present, the asker's display name), so working out
        the fingerprint costs no Slack call."""
        is_owner = principal.trust is TrustLevel.OWNER
        asker_name = "" if is_owner or stable else (self._name_resolver(ctx.user) or ctx.user)
        # controller_user_ids are bot accounts; that does not wait on bots_info.
        asker_is_bot = False if is_owner else (
            principal.is_controller or ctx.from_bot or self._asker_is_bot(ctx.user)
        )
        config = self._channels.get(ctx.channel)
        # The ledger, not the operators list, is what lets a bot act here.
        # A delegated turn holds the operator tools (ToolPolicy.operator_level),
        # so it takes the operator note too.
        operator = principal.delegated or is_channel_operator(
            config, ctx.user, is_bot=asker_is_bot and not principal.is_controller,
        )
        return CompositionContext(
            principal=principal,
            prompt=ctx.text,
            channel_mode=channel_mode,
            channel_slug=channel_slug,
            channel=ctx.channel,
            thread_ts=ctx.thread_ts,
            is_rich=rich,
            asker_name=asker_name,
            asker_id="" if is_owner else ctx.user,
            asker_is_bot=asker_is_bot,
            unaddressed=ctx.unaddressed,
            chat_level=chat_level,
            authority_granted=self._access.is_full_authority(principal),
            # The channel's disclose_mechanism (or an extension) opens the
            # mechanism note; without this the flag never reaches the prompt.
            mechanism_open=self._access.may_disclose_mechanism(principal),
            # A light turn carries no company domain knowledge.
            include_domain=(
                self._light_workdir_for(config, principal) is None
                and _domain_applies(config.workdir if config else None, Path.home())
            ),
            people=() if stable else self._present_people(ctx),
            files=ctx.files,
            missed_files=ctx.missed_files,
            watch_run_id=run_id,
            watch_out_dir=str(self._watch_results.result_dir),
            airflow_admin=bool(ctx.user) and ctx.user in airflow_admins(config),
            operator=operator,
            operator_full=principal.delegated or (operator and bool(config and config.operator_full)),
            advisor_enabled=self._advisor_active(ctx, principal, config, delegation),
            turn_tier=tier,
            turn_reads_only=reach[0],
            turn_acting_tools=reach[1],
            delegation=delegation,
            workers=self._worker_names() if delegation else (),
            request_header=request_header,
            request_excerpts=excerpts,
        )

    def _advisor_model(self) -> str:
        """The advisor model of the engine this turn runs on; "" when it has
        none or the engine is a test double without the method."""
        engine = self._engine
        if not isinstance(engine, AdvisorEngine):
            return ""
        try:
            return str(engine.advisor_model() or "")
        except (AttributeError, ConfigError):
            return ""

    def _advisor_active(
        self, ctx: RequestContext, principal: Principal, config: ChannelConfig | None,
        delegation: bool,
    ) -> bool:
        """Whether this turn runs the advisor structure: the channel allows it,
        the engine serving the turn has an advisor, the turn can delegate, and
        the speaker is the owner or a channel operator. AdvisorSection and the
        Stop hook's ADVISOR_ACTIVE both read this one judgment, so the prompt
        never asks for a call the hook does not check, or the reverse."""
        if not (delegation and advisor_enabled(config) and self._advisor_model()):
            return False
        if principal.trust is TrustLevel.OWNER or principal.delegated:
            return True
        asker_is_bot = principal.is_controller or ctx.from_bot or self._asker_is_bot(ctx.user)
        return is_channel_operator(
            config, ctx.user, is_bot=asker_is_bot and not principal.is_controller,
        )

    def _engine_env(
        self, channel: str, config: ChannelConfig | None, tier: str,
        *, advisor_active: bool = False,
    ) -> dict[str, str]:
        """Per-turn env the engine's built-in Stop hook reads (finish_review):
        POST_CHANNEL is this turn's channel, ADVISOR_ACTIVE whether this turn
        runs the advisor structure, ADVISOR_MODEL its model hint, and
        ADVISOR_CHANNELS and CODE_FIRST_CHANNELS the comma-separated channel
        IDs whose channels.json entry allows the advisor or sets code_first.

        Read per turn so an edit to channels.json applies without a restart.
        A lookup that can only answer `get` (a test double, a plugin store)
        still gets the current channel judged correctly -- the hook only asks
        whether POST_CHANNEL is in the set.
        """
        channels = self._channels
        configs: Mapping[str, ChannelConfig] = (
            channels.all() if isinstance(channels, ChannelListing) else ({channel: config} if config else {})
        )
        return {
            "TURN_TIER": tier,
            "POST_CHANNEL": channel,
            "ADVISOR_ACTIVE": "1" if advisor_active else "0",
            "ADVISOR_MODEL": self._advisor_model() if advisor_active else "",
            "ADVISOR_CHANNELS": ",".join(
                sorted(cid for cid, c in configs.items() if advisor_enabled(c))
            ),
            "CODE_FIRST_CHANNELS": ",".join(
                sorted(cid for cid, c in configs.items() if c.code_first)
            ),
            # # finish_review.named_turn also blocks an owner-name turn reference written without the honorific.
            "OWNER_NAME": self._owner_name(),
            # guard/pending_ledger: "0" drops the cross-turn ledger chain.
            _ledger.OFF_ENV: "1" if self._pending_ledger else "0",
        }

    #: Tiers whose turn the Stop hook's model verify blocks at most once.
    VERIFY_ONE_BLOCK_TIERS: frozenset[str] = frozenset({"owner_trusted", "owner"})

    def _verify_cap_env(self, tier: str) -> dict[str, str]:
        """SCA_FINISH_VERIFY_MAX_BLOCKS for guard/finish_review
        (resolve_rule_caps): 1 on an owner turn, unset otherwise."""
        if tier in self.VERIFY_ONE_BLOCK_TIERS:
            return {VERIFY_MAX_BLOCKS_ENV: "1"}
        return {}

    def _plan_gate_env(
        self, tier: str, config: ChannelConfig | None, tools: ToolSelection | None = None,
    ) -> dict[str, str]:
        """PLAN_GATE for guard/plan_start and guard/pretool/plan_gate. Only
        on a turn FlowSection applies to (same flow_applies), so no plan is
        injected where the prompt never mentions one. Absent means off."""
        chat = config is not None and (config.chat == "active" or config.mode == "chat")
        if self._plan_gate_responses <= 0 or not flow_applies(tier, chat=chat):
            return {}
        env = {PLAN_GATE_ENV: str(self._plan_gate_responses)}
        skills = scan_skills(self._plan_skills_dir) if self._plan_skills_dir is not None else []
        # Installed skills are sources too; without them the planner names systems it cannot reach.
        sources = self._plan_sources(tools, skills)
        if self._plan_workflows:
            env[PLAN_WORKFLOWS_ENV] = json.dumps(self._plan_workflows, ensure_ascii=False)
        if self._plan_intake:
            env[PLAN_INTAKE_ENV] = "1"
            if self._plan_intake_schema == 2:
                env[PLAN_INTAKE_SCHEMA_ENV] = "2"
            if sources:
                env[PLAN_SOURCES_ENV] = json.dumps(sources, ensure_ascii=False)
            if self._plan_intake_inject:
                env[INTAKE_INJECT_ENV] = "1"
            if self._plan_intake_check:
                env[PLAN_CHECK_ENV] = "1"
            if self._plan_output_check in PLAN_OUTPUT_MODES:
                env[PLAN_OUTPUT_CHECK_ENV] = self._plan_output_check
        if self._plan_refine in PLAN_REFINE_MODES:
            env[PLAN_REFINE_ENV] = self._plan_refine
        if self._plan_steps:
            env[PLAN_STEPS_ENV] = "1"
            env[PLAN_SKILLS_ENV] = json.dumps(
                [{"name": s["name"], "description": s["description"]} for s in skills], ensure_ascii=False,
            )
            if sources:
                env[PLAN_SOURCES_ENV] = json.dumps(sources, ensure_ascii=False)
        return env

    def _plan_sources(self, tools: ToolSelection | None, skills: list[dict[str, str]]) -> list[str]:
        """Tool names then skill names, without repeats."""
        names = list(tools.names) if tools is not None else []
        return list(dict.fromkeys([*names, *(s["name"] for s in skills)]))

    def _turn_plan_sources(self, tools: ToolSelection) -> list[str]:
        skills = scan_skills(self._plan_skills_dir) if self._plan_skills_dir is not None else []
        return self._plan_sources(tools, skills)

    def _delegation_env(self, tools: ToolSelection) -> dict[str, str]:
        """AGENT_DELEGATION for the guard hooks and the planner: set when this
        turn can delegate (_can_delegate), the same judgment FlowSection gets
        as ctx.delegation. Independent of
        PLAN_GATE: the serial-read denial applies on every turn. Absent means
        the hooks leave delegation wording out."""
        if not self._can_delegate(tools):
            return {}
        # The names let the planner offer only workers this profile registers
        # (plan_start.registered_workers).
        return {AGENT_DELEGATION_ENV: ",".join(self._worker_names()) or "1"}

    def _worker_names(self) -> tuple[str, ...]:
        """The subagent names of the engine's profile; () on a test double."""
        engine = self._engine
        if not isinstance(engine, AgentTableEngine):
            return ()
        try:
            agents = engine.agent_table()
        except (AttributeError, ConfigError):
            return ()
        return tuple(agents) if isinstance(agents, Mapping) else ()

    def _can_delegate(self, tools: ToolSelection) -> bool:
        """Whether this turn is told it can delegate: the tool list has Agent
        or Task (ToolSelection.can_delegate) and the engine has subagents to
        call (Engine.has_subagents). The same two conditions decide whether
        engine/claude._agent_args sends --agents, so the instructions and the
        CLI do not disagree. FlowSection (ctx.delegation) and the guard hooks
        (AGENT_DELEGATION) both read this one judgment."""
        return tools.can_delegate and self._engine.has_subagents()

    def _owner_name(self) -> str:
        if not self._owner_user_id:
            return ""
        try:
            name = self._name_resolver(self._owner_user_id) or ""
        except Exception as exc:  # noqa: BLE001 — a lookup failure only weakens one hook rule
            log.warning("오너 이름을 찾지 못했다 : %s", exc)
            return ""
        return "" if name == self._owner_user_id else name

    def _present_people(self, ctx: RequestContext) -> tuple[tuple[str, str], ...]:
        # A lookup failure just omits this from the prompt; it must not block the reply.
        if self._participants is None:
            return ()
        try:
            return self._participants(ctx.channel, ctx.thread_ts)
        except Exception as exc:  # noqa: BLE001 — a lookup failure must not block the reply, just omit this from the prompt
            log.warning("함께 있는 사람을 세지 못했다 : %s", exc)
            return ()

    def _absorb_late_addendum(
        self,
        ctx: RequestContext,
        scope: str,
        decision: SessionDecision,
        request: EngineRequest,
        response: EngineResponse,
        turn_calls: list[EngineResponse] | None = None,
        turn: _Turn | None = None,
    ) -> tuple[str, str | None]:
        # Returns (body to post, previous body). previous_body is None unless a
        # re-run happened — the loss-detection guard only runs when it's set. If the
        # re-run itself fails, the original body is posted and nothing is marked
        # consumed, since that message still hasn't been answered.
        body = response.body
        if self._late_addendum is None:
            return body, None
        try:
            addendum, addendum_ts = self._late_addendum.check(
                ctx.channel, ctx.thread_ts, ctx.ts, scope
            )
        except Exception as exc:  # noqa: BLE001 — a failed pre-send recheck must not discard the answer already produced
            log.warning("발송 전 스레드 재확인 실패 : %s", exc)
            return body, None
        if not addendum:
            return body, None

        # The addendum may ask for servers the first message did not.
        widened = select_mcp_servers(
            self._mcp_routing, f"{ctx.text}\n{addendum}", encode_servers(request.mcp_selection),
        )
        rerun = self._invoker.invoke(replace(
            request,
            prompt=late_addendum_prompt(addendum),
            resume=True,
            session_id=decision.session_id,
            mcp_selection=widened,
        ))
        if turn_calls is not None:
            turn_calls.append(rerun)
        if turn is not None and widened != request.mcp_selection:
            turn.mcp_selection = widened
            turn.request = replace(request, mcp_selection=widened)
            try:
                self._sessions.record_turn(
                    turn.key, decision.session_id,
                    mcp_servers=encode_servers(widened),
                    context_tokens=_per_call_context_tokens(rerun),
                )
            except Exception:  # a failed record must not block the answer
                log.warning("세션 컨텍스트 기록 실패", exc_info=True)
        self._audit.record(
            IncidentKind.LATE_ADDENDUM.value,
            channel=ctx.channel, thread_ts=ctx.thread_ts,
            ok=rerun.ok, added_chars=len(addendum),
        )
        new_body = (rerun.body or "").strip()
        if not rerun.ok or not new_body or is_silent(new_body):
            return body, None

        if self._consumption is not None:
            self._consumption.mark(ctx.thread_ts, addendum_ts)
        return rerun.body, body

    def _rerun_mentioned_silence(
        self,
        ctx: RequestContext,
        request: EngineRequest,
        decision: SessionDecision,
        response: EngineResponse,
    ) -> EngineResponse:
        if not should_rerun_mentioned_silence(
            response.body, from_bot=bool(ctx.from_bot), unaddressed=bool(ctx.unaddressed),
            direct_message=bool(ctx.is_direct_message),
        ):
            return response
        try:
            rerun = self._invoker.invoke(replace(
                request, prompt=MENTIONED_SILENCE_NOTE, resume=True,
                session_id=decision.session_id,
            ))
        except Exception:  # a failed rerun leaves the original silence as is
            log.warning("멘션 침묵 재실행 실패", exc_info=True)
            self._audit.record(
                "mentioned_silence_rerun", channel=ctx.channel, thread_ts=ctx.thread_ts,
                ok=False, answered=False,
            )
            return response
        new_body = (rerun.body or "").strip()
        kept = rerun.ok and bool(new_body) and not is_silent(new_body)
        self._audit.record(
            "mentioned_silence_rerun", channel=ctx.channel, thread_ts=ctx.thread_ts,
            ok=rerun.ok, answered=kept,
        )
        return rerun if kept else response

    def _rerun_owner_top_level_silence(
        self,
        ctx: RequestContext,
        principal: Principal,
        request: EngineRequest,
        decision: SessionDecision,
        response: EngineResponse,
    ) -> EngineResponse:
        config = self._channels.get(ctx.channel)
        if not should_rerun_owner_silence(
            response.body,
            owner=principal.trust is TrustLevel.OWNER and not principal.delegated,
            from_bot=bool(ctx.from_bot), ts=ctx.ts, thread_ts=ctx.thread_ts,
            answer_top_level=bool(config and config.answer_top_level),
        ):
            return response
        rerun = self._invoker.invoke(replace(
            request, prompt=OWNER_TOP_LEVEL_SILENCE_NOTE, resume=True,
            session_id=decision.session_id,
        ))
        new_body = (rerun.body or "").strip()
        kept = rerun.ok and bool(new_body) and not is_silent(new_body)
        self._audit.record(
            "owner_silence_rerun", channel=ctx.channel, thread_ts=ctx.thread_ts,
            ok=rerun.ok, answered=kept,
        )
        return rerun if kept else response

    def _recover_unposted_render(
        self,
        body: str,
        ctx: RequestContext,
        request: EngineRequest,
        decision: SessionDecision,
        turn_calls: list[EngineResponse],
    ) -> str:
        # A diagram rendered to a local PNG never reaches the thread on its
        # own. One rerun in the same session with the same tools asks for
        # the post; the first answer stays the answer, and the tool post merger
        # writes it over the file message. If the rerun still doesn't post, the
        # body says so, so nobody goes looking for a picture that isn't there.
        # Judged over every call of the turn, failed calls taken off: a post
        # the channel guard refused left nothing in the thread.
        if not rendered_without_posting(turn_calls):
            return body
        # A deleted question gets no answer; the rerun would still put
        # the diagram into whatever thread now holds these coordinates.
        if self._origin_gone(ctx):
            return body
        resumable = self._resumable(turn_calls[-1])
        posted = False
        if resumable:
            log.warning("렌더만 하고 올리지 않았다. 올리게 한다 : %s", ctx.ts)
            rerun = self._invoker.invoke(replace(
                request,
                prompt=unposted_render_prompt(ctx.channel, ctx.thread_ts),
                resume=True,
                session_id=decision.session_id,
            ))
            # Later steps read what the turn posted; the rerun is part of it.
            # The rerun also spends tokens in the same session, so the audit
            # row takes its usage table too.
            turn_calls.append(rerun)
            posted = rerun.ok and rendered_and_posted(rerun)
        else:
            log.warning("렌더만 하고 올리지 않았다. 대체 엔진 턴이라 다시 돌리지 않는다 : %s", ctx.ts)
        self._audit.record(
            IncidentKind.RENDER_WITHOUT_POST.value,
            channel=ctx.channel, thread_ts=ctx.thread_ts, recovered=posted,
            rerun=resumable,
        )
        if posted:
            return body
        return f"{body.rstrip()}\n\n{NOTICE_UNPOSTED_RENDER}"

    def _post_generated_images(
        self,
        body: str,
        ctx: RequestContext,
        since: float,
        turn_calls: Sequence[EngineResponse],
        flat: bool,
    ) -> tuple[str, str | None]:
        # Codex's image generation leaves the picture on disk; the model
        # doesn't always post it. Uploaded before the answer; the ts of
        # the file message goes to the tool post merger so the answer lands
        # in it.
        upload = self._upload_generated_images(ctx, since, turn_calls, flat)
        if upload is None or upload.ok:
            return body, upload.ts if upload else None
        return f"{body.rstrip()}\n\n{NOTICE_IMAGE_UPLOAD_FAILED}", None

    def _upload_generated_images(
        self,
        ctx: RequestContext,
        since: float,
        turn_calls: Sequence[EngineResponse],
        flat: bool,
    ) -> ImageUpload | None:
        """None when there was nothing to upload or the question is gone."""
        if self._generated_images is None:
            return None
        images = self._generated_images.pending(since, turn_calls)
        if not images:
            return None
        # A deleted question gets no answer, and no picture either.
        if self._origin_gone(ctx):
            return None
        thread_ts = None if flat else ctx.thread_ts
        return self._generated_images.upload(ctx.channel, thread_ts, images)

    def _with_watch_eta(
        self, body: str, closing: bool, watch_desc: str, run_id: str, earlier_run_id: str,
        due_raw: str | None, at: float | None = None,
    ) -> str:
        """Adds the latest time the first watch check runs, so a reply that
        leaves something to wait on always says until when. The check loop
        picks a job only after min_gap has passed and wakes every interval,
        so created + min_gap + interval is the upper bound. `at` is that time
        when the caller already computed it for registration."""
        if self._watch_eta_sec is None or self._watch_queue is None or closing:
            return body
        if not watch_desc and not self._watch_results.launched(self._watch_run_id(run_id, earlier_run_id)):
            return body
        now = self._now()
        if at is None:
            at = watch_next_check_at(watch_due_at(due_raw), now, self._watch_eta_sec)
        return body.rstrip() + f"\n\n> 다음 확인 : {format_watch_time(at, now)} 까지"

    def _footer_subagents(
        self, response: EngineResponse, decision: SessionDecision, workdir: Path | None, start: float,
    ) -> Sequence[str] | None:
        """Subagent names the turn delegated to, for the stats footer. None when
        the engine's transcript can't tell; a failed read must not drop the answer."""
        if self._turn_subagents is None:
            return None
        session = response.session_id or decision.session_id or ""
        if not session:
            return None
        try:
            return self._turn_subagents(response.engine or self._engine.name, session, workdir, start)
        except Exception as exc:  # noqa: BLE001 - a footer must never drop the answer
            log.warning("서브에이전트 푸터 조회 실패 : %s", exc)
            return None

    def _footer_tool_usage(
        self, response: EngineResponse, decision: SessionDecision, workdir: Path | None, start: float,
    ) -> tuple[Sequence[str], Sequence[str]] | None:
        """(called, blocked) tool names for the stats footer; None when unknown."""
        if self._turn_tool_usage is None:
            return None
        session = response.session_id or decision.session_id or ""
        if not session:
            return None
        try:
            return self._turn_tool_usage(response.engine or self._engine.name, session, workdir, start)
        except Exception as exc:  # noqa: BLE001 - a footer must never drop the answer
            log.warning("도구 사용 푸터 조회 실패 : %s", exc)
            return None

    def _footer_failed_tools(
        self, response: EngineResponse, decision: SessionDecision, workdir: Path | None, start: float,
    ) -> Sequence[str] | None:
        """Names of tool calls whose result was an error; None when unknown."""
        if self._turn_failed_tools is None:
            return None
        session = response.session_id or decision.session_id or ""
        if not session:
            return None
        try:
            return self._turn_failed_tools(response.engine or self._engine.name, session, workdir, start)
        except Exception as exc:  # noqa: BLE001 - a footer must never drop the answer
            log.warning("실패 도구 푸터 조회 실패 : %s", exc)
            return None

    def _footer_model(self, model: str, response: EngineResponse) -> str:
        """The model that actually ran, not the channel setting."""
        if response.model_actual:
            return response.model_actual
        engine = self._engine
        if isinstance(engine, FallbackPair) and response.engine == engine.secondary.name:
            asked = response.model_asked or "기본 모델"
            return f"{asked} ({response.engine} 대체 실행기)"
        return model

    def _resumable(self, response: EngineResponse) -> bool:
        # A fallback turn ran on the secondary, which opens a fresh session on
        # every call and drops the per-turn env (FallbackEngine._run_secondary).
        # A rerun there would get "post the same source" with no source in its
        # context and no POST_CHANNEL, so it is not attempted.
        engine = self._engine
        if not isinstance(engine, FallbackPair):
            return True
        return bool(response.engine) and response.engine != engine.secondary.name

    def _apply_guards(
        self,
        body: str,
        ctx: RequestContext,
        principal: Principal,
        request: EngineRequest,
        decision: SessionDecision,
        previous_body: str | None = None,
        turn_calls: list[EngineResponse] | None = None,
    ) -> tuple[str, str, str]:
        # A rewrite rerun is chained at most once — the second guard run
        # (is_rewrite_retry=True) has its own `rerun` ignored, which is what caps
        # this at one retry instead of looping.
        is_owner = principal.trust is TrustLevel.OWNER
        guard_ctx = GuardContext(
            channel=ctx.channel,
            thread_ts=ctx.thread_ts,
            asker_id=ctx.user,
            is_owner=is_owner,
            owner_user_id=self._owner_user_id,
            mention_names=self._mention_table(),
            request_text=ctx.text,
            previous_body=previous_body,
            recipient_bot_id=leading_recipient_bot(
                body, "" if ctx.user == self._owner_user_id else ctx.user,
                self._recipient_resolver._is_bot,
            ),
            figurative_precomputed=read_precomputed(request.engine_env.get(FIGURATIVE_OUT_ENV)),
        )
        result = self._guards.run(body, guard_ctx)
        if result.rerun is None:
            self._record_guard_incidents(ctx, result.details)
            return result.body, _watch_desc_of(result), _watch_due_of(result)

        # Read off the rerun: a guard that asks for one reports changed=False,
        # so its detail never reaches result.details.
        promise_rerun = result.rerun.reason == "promise_without_watch"
        if promise_rerun:
            self._audit.record(
                IncidentKind.PROMISE_WITHOUT_WATCH.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, snippet=(body or "")[:300],
            )
        rerun_request = replace(
            request, prompt=result.rerun.rewrite_prompt, resume=True, session_id=decision.session_id,
        )
        rerun_response = self._invoker.invoke(rerun_request)
        if turn_calls is not None:
            turn_calls.append(rerun_response)
        # A rewrite that comes back silent is a refusal, not a rewrite. Sending
        # it would put the mark itself in the channel, and RewriteLossGuard
        # would then merge it onto the previous body.
        if not rerun_response.ok or is_silent(rerun_response.body):
            self._record_guard_incidents(ctx, result.details)
            body_out = result.body
            # An untagged promise whose rewrite never arrived still must not
            # go out as-is: cut it like a failed retry does.
            if result.rerun.guard_name == BareLineRefGuard.name:
                # No rewrite arrived, so expand the bare numbers here: the
                # sentence then at least says which file and line it means.
                body_out = expand_bare_refs(body_out)
            if result.rerun.guard_name == WatchPromiseGuard.name:
                body_out = cut_untagged_promise(body_out)
                if promise_rerun:
                    self._audit.record(
                        IncidentKind.PROMISE_WITHOUT_WATCH_RETRY_FAILED.value,
                        channel=ctx.channel, thread_ts=ctx.thread_ts, rewrite="none",
                    )
            return body_out, _watch_desc_of(result), _watch_due_of(result)

        retry_ctx = replace(guard_ctx, previous_body=result.body, is_rewrite_retry=True)
        final_result = self._guards.run(rerun_response.body, retry_ctx)
        self._record_guard_incidents(ctx, final_result.details)
        return final_result.body, _watch_desc_of(final_result), _watch_due_of(final_result)

    def _record_guard_incidents(self, ctx: RequestContext, details: Mapping[str, Mapping[str, Any]]) -> None:
        wrong = details.get(AddresseeGuard.name)
        if wrong:
            self._audit.record(
                IncidentKind.WRONG_ADDRESSEE.value, channel=ctx.channel, thread_ts=ctx.thread_ts,
                wrong_target=wrong.get("wrong_target"),
            )
        loss = details.get(RewriteLossGuard.name)
        if loss:
            self._audit.record(
                IncidentKind.REWRITE_LOSS.value, channel=ctx.channel, thread_ts=ctx.thread_ts,
                before_chars=loss.get("before_chars"), after_chars=loss.get("after_chars"),
            )
        plain = details.get(PlainMentionGuard.name)
        if plain:
            self._audit.record(
                IncidentKind.PLAIN_MENTION.value, channel=ctx.channel, thread_ts=ctx.thread_ts,
                names=plain.get("names"),
            )
        if (details.get(WatchPromiseGuard.name) or {}).get("promise_without_watch_retry_failed"):
            self._audit.record(
                IncidentKind.PROMISE_WITHOUT_WATCH_RETRY_FAILED.value,
                channel=ctx.channel, thread_ts=ctx.thread_ts, rewrite="still_promised",
            )
        fig = details.get(FigurativeGuard.name)
        if fig:
            self._audit.record(
                IncidentKind.FIGURATIVE_FIX.value, channel=ctx.channel, thread_ts=ctx.thread_ts,
                mode=fig.get("mode"), fixes=fig.get("fixes"),
                source=fig.get("source"), dropped=fig.get("dropped"), rejected=fig.get("rejected"),
            )

    def _drop_closing_conflicts(
        self, body: str, watch_desc: str, ctx: RequestContext,
    ) -> tuple[str, str]:
        """A closing reply cannot also wait: drops its ASK tag and watch."""
        clean, had_ask = take_ask_tag(body)
        if watch_desc or had_ask:
            self._audit.record(
                IncidentKind.CLOSING_TAG_CONFLICT.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, watch=watch_desc[:300], ask=had_ask,
            )
        return clean, ""

    def _close_thread(self, ctx: RequestContext) -> None:
        """Releases the thread's pending watches and awaiting state once a
        closing reply is posted. Cleanup failures never undo the post."""
        closed: list[str] = []
        try:
            if self._watch_queue is not None:
                closed = self._watch_queue.close_thread(ctx.channel, ctx.thread_ts)
            if self._awaiting is not None:
                self._awaiting.set_awaiting(ctx.channel, ctx.thread_ts, False)
        except Exception as exc:  # noqa: BLE001 — the answer is already sent
            log.warning("종결 스레드 정리 실패 : %s", exc)
            return
        if self._reactions is not None:
            for msg_ts in closed:
                try:
                    self._reactions.mark_done(ctx.channel, msg_ts)
                except Exception as exc:  # noqa: BLE001 — cosmetic
                    log.error("감시 표식 정리 실패 : 채널 %s, %s", ctx.channel, exc)
        self._audit.record(
            IncidentKind.THREAD_CLOSED.value, channel=ctx.channel,
            thread_ts=ctx.thread_ts, watches=len(closed),
        )

    def _apply_ask_tag(self, body: str, ctx: RequestContext, *, closing: bool = False) -> str:
        """Strips `[[ASK]]` and records the awaiting-reply state it (or a
        plain-vocabulary question) implies.

        Runs after guards so the tag is read from the final body, not a
        draft a guard might still rewrite. Writes the state unconditionally
        when a store is wired — a turn that isn't waiting on a reply has to
        clear the thread's previous mark, or an old "awaiting" stays stuck
        on from a prior turn that was never resolved.
        """
        clean, had_tag = take_ask_tag(body)
        if self._awaiting is not None:
            waiting = not closing and (had_tag or self._gate.asked_back(clean))
            self._awaiting.set_awaiting(ctx.channel, ctx.thread_ts, waiting)
            if waiting:
                self._audit.record(
                    IncidentKind.AWAITING_REPLY.value, channel=ctx.channel,
                    thread_ts=ctx.thread_ts, by="tag" if had_tag else "pattern",
                )
        return clean

    def _record_delegation(
        self,
        ctx: RequestContext,
        principal: Principal,
        recipient: Recipient | None,
        posted: Sequence[str],
        body: str,
    ) -> None:
        """Writes the posted ts into the delegation ledger when the owner's
        own turn just addressed a bot.

        Only the owner's turn writes a delegation. A delegated turn writes
        only a kind=reply row back to the bot that started it, which no
        receiver treats as a delegation, so a delegation cannot chain. A
        bot mentioned inside a reply to the owner is not a hand-over; only a
        resolved bot recipient is. The answer is already up, so a write
        failure is logged and the turn stays a success.
        """
        if self._delegation_recorder is None or recipient is None or recipient.kind != "bot":
            return
        if posted and principal.delegated:
            # A delegated turn handing its result back to the bot that
            # delegated it. Recorded as kind=reply with origin_ts = the
            # delegating message, so the delegator can open execution tools
            # for this one result message only. Any delegated turn writes this
            # row, including the delegator's own reply turn. It opens nothing by
            # itself: a plain receiver ignores kind=reply rows, and the
            # delegator accepts one only when origin_ts is a kind-less
            # owner-turn row in its own ledger. A reply row answering a
            # reply row therefore opens nothing (DelegationLedger.lookup).
            if not ctx.user or recipient.bot_id != ctx.user:
                return
            try:
                n = self._delegation_recorder.record(
                    ctx.channel, ctx.thread_ts, ctx.ts, tuple(posted), recipient.bot_id,
                    scope=body, kind="reply",
                )
            except Exception:
                log.exception("위임 회신을 원장에 적지 못했다 : %s", ctx.ts)
                return
            if n:
                self._audit.record(
                    IncidentKind.DELEGATION_RECORDED.value, channel=ctx.channel,
                    thread_ts=ctx.thread_ts, message_ts=ctx.ts, to=recipient.bot_id,
                    # AuditLog.record's first parameter is itself named kind, so the
                    # keyword cannot be reused here without a TypeError.
                    posted=list(posted), delegation_kind="reply",
                )
            return
        if not posted or principal.trust is not TrustLevel.OWNER:
            return
        if not ctx.user or ctx.user not in self._owner_ids:
            return
        try:
            n = self._delegation_recorder.record(
                ctx.channel, ctx.thread_ts, ctx.ts, tuple(posted), recipient.bot_id, scope=body,
            )
        except Exception:
            log.exception("위임 원장에 적지 못했다 : %s", ctx.ts)
            return
        if n:
            self._audit.record(
                IncidentKind.DELEGATION_RECORDED.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, message_ts=ctx.ts, to=recipient.bot_id,
                posted=list(posted),
            )

    def _resolve_recipient(
        self, body: str, ctx: RequestContext,
    ) -> tuple[str, bool, Recipient | None]:
        """Resolves the trailing `[[RECIPIENT:...]]` tag into a concrete
        recipient and forces the leading mention a bot recipient needs to be
        notified.

        Returns `(body, blocked, recipient)`. When the tag names a bot (or an ASKER that
        turns out to be a bot), the body comes back with a `<@id>` prefix and
        any wrong leading bot-mention stripped. When there is no resolvable
        recipient and enforcement is on, `blocked=True` tells `handle` to
        withhold the body and post the notice instead. With enforcement
        off the tag is still stripped and the body published as-is, so an
        unconfigured bot never falls silent over a missing tag.
        """
        # The owner is never a bot; skipping it keeps owner turns free of a
        # users.info round trip now that an untagged reply also checks the asker.
        asker = "" if ctx.user == self._owner_user_id else ctx.user
        clean, recipient = self._recipient_resolver.resolve(body, asker)
        if recipient is None and self._require_recipient:
            # Hand back the original body so the audit snippet shows what was
            # withheld; it is not published on this path.
            return body, True, None
        return clean, False, recipient

    def _retry_recipient_tag(
        self,
        body: str,
        ctx: RequestContext,
        request: EngineRequest,
        decision: SessionDecision,
        response: EngineResponse,
        turn_calls: list[EngineResponse],
    ) -> tuple[str, bool, Recipient | None]:
        """Asks the model once more for just the recipient tag of a reply that
        came back without one.

        The body stays with the code; only the tag is taken from the rerun, so
        a rerun that rewrites the answer can't change what is posted. The
        rerun has every tool forbidden: it resumes the same session, and the
        first turn may already have filed a ticket or sent a message that a
        tool-carrying rerun could repeat. Returns `(body, blocked, recipient)` the same
        way `_resolve_recipient` does.
        """
        self._audit.record(
            IncidentKind.MISSING_RECIPIENT.value, channel=ctx.channel,
            thread_ts=ctx.thread_ts, snippet=body[:300],
        )
        if not self._resumable(response):
            # A fallback turn's secondary opens a fresh session that never saw
            # the answer, so it has nothing to choose a recipient for.
            self._audit.record(
                IncidentKind.MISSING_RECIPIENT_RETRY.value, channel=ctx.channel,
                thread_ts=ctx.thread_ts, attempted=False, ok=False, recovered=False, tag=None,
            )
            return body, True, None
        rerun = self._invoker.invoke(replace(
            request,
            prompt=missing_recipient_prompt(),
            resume=True,
            session_id=decision.session_id,
            tools=ToolSelection.forbid_all(),
        ))
        turn_calls.append(rerun)
        tag = pick_recipient_tag(rerun.body) if rerun.ok else None
        blocked = True
        recipient: Recipient | None = None
        if tag:
            # Drop a tag the first pass could not resolve (a BOT: id that is no
            # bot) before appending the new one; left in place it would be
            # read again instead of the choice just made.
            held, _ = take_recipient_tag(body)
            body, blocked, recipient = self._resolve_recipient(f"{held.rstrip()}\n{tag}", ctx)
        self._audit.record(
            IncidentKind.MISSING_RECIPIENT_RETRY.value, channel=ctx.channel,
            thread_ts=ctx.thread_ts, attempted=True, ok=rerun.ok, recovered=not blocked,
            tag=tag, reply=(rerun.body or "")[:300],
        )
        return body, blocked, recipient

    def _strip_publish_markers(self, body: str, ctx: RequestContext) -> str:
        """Last body pass before publish: strips every leftover `[[...]]`
        marker line so it never reaches the channel.

        Runs after the ASK/NOWATCH tags are taken and the RECIPIENT tag is
        resolved (`_resolve_recipient`), so those known markers are already
        gone. A declared marker left over is a leak (`control_tag_leak`), an
        undeclared one is `unknown_tag`; both are logged, not silently eaten.
        """
        body, dropped = strip_control_tags(body)
        known, unknown = split_leaked_tags(dropped)
        # A declared marker still here means its own handler missed it:
        # e.g. a mid-body RECIPIENT, or a WATCH_DONE outside a watch check.
        if known:
            self._audit.record(
                IncidentKind.CONTROL_TAG_LEAK.value,
                channel=ctx.channel,
                thread_ts=ctx.thread_ts,
                tags=known,
            )
        if unknown:
            self._audit.record(
                IncidentKind.UNKNOWN_TAG.value,
                channel=ctx.channel,
                thread_ts=ctx.thread_ts,
                tags=unknown,
            )
        return body

    def _earlier_launch_note(self, earlier_run_id: str) -> str:
        """Tells a post-reset retry that the attempt before it already started
        background work, or "" when it started none."""
        if not earlier_run_id or not self._watch_results.launched(earlier_run_id):
            return ""
        path = self._watch_results.path_for(earlier_run_id)
        return (
            "앞선 시도가 이 요청의 백그라운드 작업을 이미 시작했다. "
            f"결과 파일 : {path}\n"
            "같은 작업을 다시 시작하지 말고 이 파일로 진행 상황을 확인해 답해라."
        )

    def _watch_run_id(self, run_id: str, earlier_run_id: str) -> str:
        """Which result file the watch should read after a possible reset.

        The retry's own file wins when it launched work. Otherwise the earlier
        attempt's file is the only work running for this request, and the
        retry's name points at a file that will never appear.
        """
        if not earlier_run_id or self._watch_results.launched(run_id):
            if earlier_run_id and self._watch_results.launched(earlier_run_id):
                log.warning(
                    "세션 리셋 전후 두 시도가 모두 백그라운드 작업을 띄웠다 : %s, %s",
                    earlier_run_id, run_id,
                )
            return run_id
        if self._watch_results.launched(earlier_run_id):
            return earlier_run_id
        return run_id

    def _watch_desc_for_launched(self, workdir: Path, run_id: str) -> str:
        """What to watch when the engine launched background work but emitted
        no tag."""
        if not self._watch_results.launched(run_id):
            return ""
        return LAUNCHED_WATCH_DESC

    def _origin_gone(self, ctx: RequestContext) -> bool:
        """Whether the question is definitely deleted. A watch follow-up has no
        Slack message behind its ts, so the lookup would always read as gone."""
        if (getattr(ctx, "extra", None) or {}).get(WATCH_FOLLOWUP_KEY):
            return False
        return self._origin_alive is not None and self._origin_alive.alive(ctx.channel, ctx.ts) is False

    def _register_watch(
        self, ctx: RequestContext, principal: Principal, description: str,
        workdir: Path, run_id: str, due_at: float | None = None,
        report_due_at: float | None = None,
    ) -> bool:
        if self._watch_queue is None:
            return False
        followup = bool((getattr(ctx, "extra", None) or {}).get(WATCH_FOLLOWUP_KEY))
        try:
            self._watch_queue.enqueue(
                ctx.channel, ctx.thread_ts, description,
                # A follow-up's ts is no message: no marks, no deletion check.
                msg_ts="" if followup else ctx.ts, trust=principal.trust,
                # Kept so the check turn runs as the person who registered it.
                # The follow-up flag carries the one-per-chain cap forward.
                extra={
                    **({"user": ctx.user} if ctx.user else {}),
                    **({WATCH_FOLLOWUP_KEY: True} if followup else {}),
                } or None,
                # Pinned here rather than recomputed at check time: the channel
                # config can change in between, and the result of the work sits
                # under the directory the request actually ran in.
                workdir=str(workdir),
                run_id=run_id,
                due_at=due_at,
                **({"report_due_at": report_due_at} if report_due_at is not None else {}),
            )
        except Exception as exc:  # noqa: BLE001 — the answer is already sent; a retry on this failure would double-post it
            log.warning("감시 등록 실패 : %s", exc)
            return False
        log.info("감시 등록 : %s", description[:80])
        return True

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
        if turn.context_reset and turn.context_reset_reason:
            extra["context_reset_reason"] = turn.context_reset_reason
        # Left out when unknown, the same way model_actual is, so a missing key
        # never reads as "read".
        if turn.tier:
            extra["tier"] = turn.tier
        if answer is not None:
            extra["answer"] = answer.body
            extra["question"] = answer.question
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
        model_usage_record = model_usage_audit(model_usage.table) if model_usage else None
        if model_usage_record:
            extra[MODEL_USAGE_KEY] = model_usage_record
            # The session the table counts. After a context reset or a
            # failed run it can differ from the row's session_id, and the
            # rollup subtracts within one session.
            session = (model_usage.session_id if model_usage else None) or decision.session_id
            if session:
                extra[MODEL_USAGE_SESSION_KEY] = session
        if failure:
            extra["failure"] = failure
        if failure_detail:
            extra["failure_detail"] = str(failure_detail)
        extra.update(self._route_shadow_fields(ctx, decision.resume))
        plan_session = (model_usage.session_id if model_usage else None) or decision.session_id
        if turn.ack is not None:
            extra.update(turn.ack.outcome.audit_fields())
        extra.update(self._plan_workflow_fields(
            plan_session, workdir=turn.workdir, start=self._now() - turn.elapsed,
        ))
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
            first_reaction_sec=self._first_reaction_sec(ctx),
            queue_wait_sec=self._queue_wait_sec(ctx),
            usage=response.usage.as_audit_dict() if response.usage is not None else None,
            user=ctx.user,
            turns=response.turns,
            **extra,
        )

    def _plan_workflow_fields(
        self, session_id: str | None, *, workdir: Path | None, start: float,
    ) -> dict[str, Any]:
        """Fields recording the plan call's workflow classification on the request row. Record-only.

        Planning is async, so the plan may be missing or unfinished when the row is written.
        The reason a classification could not be read goes to `plan_status`.

        - ok: classified; plan_workflow_id, plan_workflow_confidence, plan_workflow_reason
        - ok_no_workflow: plan succeeded but the value was outside the candidates and dropped
        - pending/timeout/error:*/bad_output: the plan file's status as is
        - no_plan_file: no plan file (hook did not run for this request or session path not found)
        - stale: plan file predates this request
        - read_error: read raised
        """
        if not (self._plan_workflows or self._plan_intake) or self._plan_result is None:
            return {}
        try:
            plan = (
                self._plan_result(self._engine.serving_name(), session_id, workdir)
                if session_id else None
            )
        except Exception as exc:  # recording must not block the request
            log.warning("계획 파일 읽기 실패", exc_info=True)
            return {"plan_status": "read_error", "plan_error": f"{type(exc).__name__}"[:80]}
        if not plan:
            return {"plan_status": "no_plan_file"}
        stamp = plan.get("finished_at") or plan.get("started_at")
        if isinstance(stamp, (int, float)) and stamp < start - 1.0:
            return {"plan_status": "stale"}
        status = str(plan.get("status") or "unknown")
        fields: dict[str, Any] = {"plan_status": status}
        if status != "ok":
            return fields
        if self._plan_intake:
            fields.update(self._plan_intake_fields(plan))
        if not self._plan_workflows:
            return fields
        if plan.get("workflow") and plan.get("workflow_confidence"):
            fields["plan_workflow_id"] = plan["workflow"]
            fields["plan_workflow_confidence"] = plan["workflow_confidence"]
            if plan.get("workflow_reason"):
                fields["plan_workflow_reason"] = str(plan["workflow_reason"])[:200]
        else:
            fields["plan_status"] = "ok_no_workflow"
        return fields

    @staticmethod
    def _plan_intake_fields(plan: Mapping[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        for key, limit in (("intent", 200), ("ack", 300), ("ask", 200)):
            value = plan.get(key)
            if isinstance(value, str) and value:
                fields[f"plan_{key}"] = value[:limit]
        view = intake_view(dict(plan))
        for key, items in (("assumed", view.assumed), ("missing", view.missing)):
            if items:
                fields[f"plan_{key}"] = [str(item)[:100] for item in items[:5]]
        checks = view.checks
        if checks is not None:
            fields["plan_checks_count"] = len(checks)
            fields["plan_checks"] = [
                {"what": str(item.get("what", ""))[:100], "how": str(item.get("how", ""))[:100]}
                for item in checks[:5] if isinstance(item, dict)
            ]
        return fields

    def _route_shadow_fields(self, ctx: RequestContext, resumed: bool) -> dict[str, Any]:
        """Rule router result fields for the request row. Record-only (shadow).

        Router exceptions are swallowed and left only in `route_error`.
        Misses (deep, matched False) write fields too.
        """
        try:
            decision = route(
                ctx.text, ctx.channel, ThreadContext(has_prior_bot_reply=resumed),
                call_names=self._call_names, other_bot_names=self._other_bot_names,
            )
        except Exception as exc:  # shadow recording must not block the request
            log.warning("라우터 실행 실패", exc_info=True)
            return {"route_error": f"{type(exc).__name__}: {exc}"[:200]}
        return {
            "route_workflow_id": decision.workflow_id,
            "router_version": decision.router_version,
            "route_reason": decision.reason,
            "route_matched": decision.matched,
        }

    def _time_breakdown(self, turn: _Turn) -> RequestTiming | None:
        if self._request_timing is None:
            return None
        response = turn.response
        try:
            return self._request_timing.compute(
                engine=response.engine,
                session_id=response.session_id or turn.decision.session_id or "",
                start=turn.start,
                engine_start=turn.engine_start,
                engine_end=turn.engine_end,
                end=turn.start + turn.elapsed,
                queue_wait_sec=self._pickup_wait_sec(turn.ctx, turn.start),
                mono_elapsed=turn.mono_elapsed,
            )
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

    @staticmethod
    def _pickup_wait_sec(ctx: RequestContext, start: float) -> float | None:
        """Message posted to handler start. Unlike the top-level
        queue_wait_sec, which only a requeued request carries, every request
        has this wait, and leaving it out reads as 0."""
        try:
            return max(0.0, start - float(ctx.ts))
        except (TypeError, ValueError):
            return None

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

    @staticmethod
    def _first_reaction_sec(ctx: RequestContext) -> float | None:
        if ctx.first_reaction_at is None:
            return None
        try:
            return ctx.first_reaction_at - float(ctx.ts)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _queue_wait_sec(ctx: RequestContext) -> float | None:
        if not ctx.requeued or ctx.queued_at is None:
            return None
        try:
            return time.time() - ctx.queued_at
        except TypeError:
            return None

    def _mark_processing(self, ctx: RequestContext) -> None:
        if self._reactions is not None:
            self._reactions.mark_processing(ctx.channel, ctx.ts)






@dataclass
class _Turn:
    """One request's state, handed from each stage of `_handle` to the next."""

    ctx: RequestContext
    start: float
    # Wall clock alone can't distinguish "actually slow" from "device slept".
    mono_start: float
    principal: Principal
    model: str
    effort: str
    config: ChannelConfig | None
    workdir: Path
    rich: bool
    # A flat_reply channel posts straight to the channel, not a thread off
    # the triggering message.
    flat: bool
    # Thread reply that is also sent to the channel (broadcast_reply).
    broadcast: bool
    channel_mode: str
    channel_slug: str
    chat_level: str
    scope: str
    tier: str
    tools: ToolSelection
    delegation: bool
    key: SessionKey
    fingerprint: str
    decision: SessionDecision
    run_id: str
    mcp_selection: frozenset[str] | None
    progress_log: Path | None
    request: EngineRequest
    reach: tuple[bool, tuple[str, ...]]
    context_reset: bool
    context_reset_reason: str
    # Rendered retrieval excerpts, their paths and the audit fields. Worked out
    # once: the new-session retry composes again and must not search again.
    excerpts: str = ""
    excerpt_paths: tuple[str, ...] = ()
    retrieval_audit: dict[str, Any] = field(default_factory=dict)
    # The run_id of the attempt before a session reset, kept so its
    # background work stays watched after the retry mints a new name.
    earlier_run_id: str = ""
    ack: IntakeAck | None = None
    response: EngineResponse = field(init=False)
    # Every engine call that may have run tools for this answer: the render
    # check reads them together, since a rerun can post what the first
    # call only rendered, or render what the first call never touched.
    calls: list[EngineResponse] = field(default_factory=list)
    engine_start: float = 0.0
    engine_end: float = 0.0
    elapsed: float = 0.0
    mono_elapsed: float = 0.0
    timing: RequestTiming | None = None

    @property
    def broadcast_kwargs(self) -> dict[str, bool]:
        """Passed to the publisher only when broadcast_reply is on, so the
        default call stays what it was."""
        return {"broadcast": True} if self.broadcast else {}


@dataclass(frozen=True)
class _Draft:
    """The answer after guards and control tags, before it is rendered for Slack."""

    body: str
    watch_desc: str
    watch_due_raw: str | None
    closing: bool
    had_nowatch: bool
    recipient: Recipient | None


@dataclass(frozen=True)
class _Delivery:
    posted: bool
    # The thread parent the answer went under, "" when nothing went up.
    ts: str
    # The answer's own message ts, one per chunk.
    parts: tuple[str, ...]
    # What the posted message holds, after the publisher's own rewrites.
    body: str
    error: str = ""


@dataclass(frozen=True)
class _AnswerFields:
    """What a posted reply leaves in its audit row for the review paths."""

    body: str
    question: str
    parts: tuple[str, ...]


@dataclass(frozen=True)
class _TurnModelUsage:
    table: Mapping[str, ModelUsage]
    #: The session of the call that reported the table, when it said.
    session_id: str


def _turn_model_usage(turn_calls: Sequence[EngineResponse]) -> _TurnModelUsage | None:
    """The per-model table that covers every engine call of this turn.

    Reruns (late addendum, guard rewrite, render recovery) resume the same
    session, and the table is session-cumulative, so the last call that
    carries one already holds the earlier calls' tokens. Recording the first
    call's table would leave the reruns -- often an advisor call among them --
    out of the request row.
    """
    for response in reversed(turn_calls):
        if response.model_usage:
            return _TurnModelUsage(response.model_usage, response.session_id or "")
    return None


_THRESHOLD_RESET_NOTE = (
    "[이전 세션의 컨텍스트가 커져 새 세션으로 이어 갑니다. 아래 스레드 기록이 "
    "지금까지의 대화이고, 앞선 답도 그 안에 있습니다.]"
)
_SYSTEM_PROMPT_RESET_NOTE = (
    "[지침이 바뀌어 새 세션으로 이어 갑니다. 아래 스레드 기록이 지금까지의 "
    "대화이고, 앞선 답도 그 안에 있습니다. 앞선 답은 바뀌기 전 지침으로 쓴 것이니 "
    "이번 답은 지금 지침을 따릅니다.]"
)


def turn_token_warning(response: EngineResponse, warn_at: int) -> str:
    """Logged rather than blocking the answer: cutting the turn at a limit
    would lose its answer.
    """
    usage = response.usage
    if warn_at <= 0 or usage is None:
        return ""
    total = (
        int(usage.input_tokens or 0)
        + int(usage.cache_read_tokens or 0)
        + int(usage.cache_creation_tokens or 0)
        + int(usage.output_tokens or 0)
    )
    if total < warn_at:
        return ""
    calls = response.turns if isinstance(response.turns, int) and response.turns > 0 else 1
    return f"턴 토큰 {total} 이 임계 {warn_at} 을 넘었다 (엔진 호출 {calls}회)"


def _per_call_context_tokens(response: EngineResponse) -> int:
    """Per-call context tokens for this turn (input + cache_read + cache_creation).

    Response usage is the sum over every call in the turn, so it is divided by the
    call count. Later calls are larger, so the result runs slightly below the last
    call and a reset triggers that much later.
    """
    usage = response.usage
    if usage is None:
        return 0
    total = (
        int(usage.input_tokens or 0)
        + int(usage.cache_read_tokens or 0)
        + int(usage.cache_creation_tokens or 0)
    )
    calls = response.turns if isinstance(response.turns, int) and response.turns > 0 else 1
    return total // calls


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


def _watch_desc_of(result: Any) -> str:
    detail = result.details.get(WatchPromiseGuard.name) or {}
    return str(detail.get("watch_desc") or "")


def _watch_due_of(result: Any) -> str:
    """Raw `YYYY-MM-DD` string from the `[[WATCH@...]]` tag, if any. Empty
    means no deadline — the same as a plain `[[WATCH: ...]]` tag."""
    detail = result.details.get(WatchPromiseGuard.name) or {}
    return str(detail.get("watch_due") or "")


def _with_request_header(header: str, prompt: str) -> str:
    """The user prompt with this request's values in front, or as is when
    there are none (RequestPipeline._compose_system_prompt)."""
    return f"{header}\n\n{prompt}" if header else prompt
