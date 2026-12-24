"""Dependency bundles for ``RequestPipeline``.

Each bundle groups constructor arguments that are read together. Field names
equal the argument names they replace, so no two bundles share a field name.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..auth.delegation import DelegationRecorder
from ..auth.execution_policy import ExecutionPolicy
from ..auth.tools import ToolPolicy
from ..config.channel import ChannelConfig
from ..engine.base import Engine, EngineResponse
from ..engine.runner import EngineInvoker
from ..guard.figurative import FigurativeGuard
from ..guard.pipeline import GuardPipeline
from ..observability.langfuse_stage_spans import StageSpanPublisher
from ..observability.progress import ProgressCoordinator
from ..observability.request_timing import RequestTimingCalculator
from ..observability.response_archive import ResponseArchive
from ..observability.slow_report import SlowRequestReporter
from ..prompt.composer import PromptComposer
from ..prompt.retrieval import RetrievalConfig
from ..reliability.watchjobs import WatchJobPort
from ..reliability.watchresult import WatchResultReader
from ..routing.route_activation import RouteActivation
from ..session.awaiting import AwaitingPort
from ..session.manager import SessionManager
from ..slack.generated_images import GeneratedImagePoster
from ..slack.late_addendum import LateAddendumChecker, ThreadConsumption
from ..slack.origin_alive import OriginAliveChecker
from ..slack.tool_post import ToolPostMerger
from ..slack.transcribe import TranscribeFn
from .ack_claims import AckClaims
from .auto_resume import AutoResume
from .pipeline_ports import (
    AccessPolicyPort,
    AuditPort,
    ChannelLookupPort,
    PublisherPort,
    ReactionPort,
    ThreadLedgerPort,
    TranscriptPort,
)


@dataclass(frozen=True, kw_only=True)
class PlanOptions:
    # > 0 turns on the engine planner (guard/plan_start) and its one-time
    # injection (guard/pretool/plan_gate). Set as PLAN_GATE on turns
    # FlowSection applies to; 0 leaves it off.
    plan_gate_responses: int = 0
    # {workflow id: description} the planner classifies each request into
    # (guard/plan_start, record only). Empty leaves classification off.
    plan_workflows: Mapping[str, str] | None = None
    # True asks the planner for intake fields too (SCA_PLAN_INTAKE, record only).
    plan_intake: bool = False
    # "combined" has the planner refine the request first (SCA_PLAN_REFINE).
    plan_refine: str = ""
    plan_intake_inject: bool = False
    plan_intake_check: bool = False
    # True asks the planner for ordered steps and writes the step ledger (SCA_PLAN_STEPS).
    plan_steps: bool = False
    # Where the bot's skills live; scanned per turn for SCA_PLAN_SKILLS.
    plan_skills_dir: Path | None = None
    plan_intake_schema: int = 1
    plan_output_check: str = ""
    # (engine name, session id) -> the planner's plan file content or None.
    # Lets the request row carry the classification; None leaves the row
    # without plan_* fields.
    plan_result: Callable[[str, str, Path | None], Mapping[str, Any] | None] | None = None
    # (engine, session id, cwd the engine ran in) -> session transcript path.
    transcript_file: Callable[[str, str, Path | None], Path | None] | None = None
    plan_prestart: bool = False
    # False sets SCA_PLAN_NOWAIT: worker calls do not wait for a running prestart.
    plan_prestart_wait: bool = True
    # --effort of the planner call (SCA_PLAN_EFFORT); empty keeps the CLI default.
    plan_effort: str = ""
    # True opens the lite type to the real path (SCA_LITE_OPEN).
    lite_open: bool = False
    # The main runs lookups itself on an owner or delegated turn (guard/main_direct).
    main_direct_reads: bool = False
    # Env of the single-change lite path (guard/lite_change.env_for); empty keeps it closed.
    lite_change_env: Mapping[str, str] = field(default_factory=dict)
    # Which router workflows branch onto an existing path (routing/route_activation); default none.
    route: RouteActivation = field(default_factory=RouteActivation)


@dataclass(frozen=True, kw_only=True)
class AckOptions:
    # Posts the planner's ack once when the answer is still unfinished
    # intake_ack_after_sec after the request started.
    intake_ack: bool = False
    intake_ack_after_sec: float = 12.0
    # The claude main model's `ACK:` line becomes the ack (RuntimeSettings.main_ack).
    main_ack: bool = False
    # First-ack claim files shared with the ingress process; None leaves this pipeline the only poster.
    ack_claims: AckClaims | None = None


@dataclass(frozen=True, kw_only=True)
class TurnInspection:
    # (engine name, session id) -> names of the tools the turn called, None
    # when unreadable. Feeds the audit-only handoff claim check.
    turn_tools: Callable[[str, str], Sequence[str] | None] | None = None
    # (engine, session id, workdir, turn start) -> subagent names, None when unreadable. For the footer.
    turn_subagents: Callable[[str, str, Path | None, float], Sequence[str] | None] | None = None
    turn_tool_usage: Callable[[str, str, Path | None, float], tuple[Sequence[str], Sequence[str]] | None] | None = None
    turn_failed_tools: Callable[[str, str, Path | None, float], Sequence[str] | None] | None = None
    turn_model: Callable[[str, str, Path | None, float], str | None] | None = None
    codex_review: Any = None
    # Splits each request's wall time into items for its audit row (time_breakdown); None omits it.
    request_timing: RequestTimingCalculator | None = None
    slow_reporter: SlowRequestReporter | None = None
    # (engine, session id, workdir, turn start epoch, origin channel, origin
    # ts) -> posts a troubleshoot-channel alert and runs the heal turn for
    # any tool the turn had blocked. None leaves the feature off. Runs in a
    # spawned thread after the answer is up, so it never delays the reply.
    blocked_selfheal: Callable[[str, str, Path | None, float, str, str], None] | None = None
    command_fail_notify: Callable[[str, str, Path | None, float, str, str], None] | None = None


@dataclass(frozen=True, kw_only=True)
class WatchPorts:
    watch_queue: WatchJobPort | None = None
    watch_results: WatchResultReader
    # Seconds from registration to the latest first watch check. None
    # # leaves the next-check line off.
    watch_eta_sec: float | None = None


@dataclass(frozen=True, kw_only=True)
class Records:
    # Feeds the learning batch — without it, that batch has nothing to read.
    response_archive: ResponseArchive | None = None
    # Per-thread question/answer ledger; a new session gets it ahead of the
    # history, which is cut short.
    thread_ledger: ThreadLedgerPort | None = None
    # Shows which step is running while the engine works. None means no
    # display at all; with one, each channel's `progress` setting decides.
    progress: ProgressCoordinator | None = None
    stage_spans: StageSpanPublisher | None = None


@dataclass(frozen=True, kw_only=True)
class PeopleLookups:
    name_resolver: Callable[[str], str] = lambda user_id: user_id
    # For AskerSection's bot-only branch. Looked up only for non-owner
    # askers, since the owner is a person by definition.
    asker_is_bot: Callable[[str], bool] = lambda user_id: False
    mention_table: Callable[[], Mapping[str, str]] = dict
    # Optional to avoid an extra Slack lookup where it's not needed.
    participants: Callable[[str, str], tuple[tuple[str, str], ...]] | None = None
    linked_threads: Callable[[str, str, Sequence[Mapping[str, Any]], bool, str], str] | None = None


@dataclass(frozen=True, kw_only=True)
class ReplyDelivery:
    # Optional to avoid an extra Slack lookup where it's not needed.
    late_addendum: LateAddendumChecker | None = None
    # Confirms the question message is still in its thread right before the
    # reply is posted. Optional: without it the reply publishes as before,
    # so a profile with no wiring degrades to "publish anyway".
    origin_alive: OriginAliveChecker | None = None
    # Writes the final answer over a file message the engine already
    # posted through a tool this turn, instead of a second reply. None
    # posts as before.
    tool_post_merger: ToolPostMerger | None = None
    # Uploads pictures a codex turn made and never posted. The tool
    # post merger then writes the answer over that file message. None
    # leaves them on disk as before.
    generated_images: GeneratedImagePoster | None = None
    # Shared with the caller so both the late-addendum check and the queue see
    # the same consumed-messages record.
    consumption: ThreadConsumption | None = None
    # Writes the ts of an owner-turn reply addressed to a bot into the
    # delegation ledger that bot reads. None: this bot never delegates.
    delegation_recorder: DelegationRecorder | None = None
    # When True, a reply with no `[[RECIPIENT:...]]` tag gets one tool-less
    # re-ask for the tag alone; still none, and the turn ends silent. The
    # deployment default is on (RuntimeSettings); this component default
    # stays off so a pipeline built without settings publishes rather than
    # goes quiet.
    require_recipient: bool = False
    # None skips persisting the awaiting-reply state entirely -- the
    # [[ASK]] tag still gets stripped either way, since leaving it in
    # the posted body would expose an internal protocol marker.
    awaiting: AwaitingPort | None = None
    # Transcribes voice attachments. Called here rather than at intake: on the
    # socket handler thread it would hold up the intake mark and later events.
    # None carries a failure reason on the attachment instead.
    transcriber: TranscribeFn | None = None


@dataclass(frozen=True, kw_only=True)
class TurnPolicy:
    # Without this the engine gets an empty tool list, which for the Claude
    # CLI means no tools at all.
    tool_policy: ToolPolicy | None = None
    # Sets the guarantee this request demands of the engine. Defaulted
    # rather than injected so no assembly path can leave it unset and
    # silently drop enforcement.
    execution_policy: ExecutionPolicy | None = None
    # settings.mcp_routing. None selects nothing, leaving every MCP server on.
    mcp_routing: Mapping[str, Any] | None = None
    # settings.turn_token_warn. Logs a warning once this turn's token total reaches
    # it; 0 or less turns it off. The answer is never blocked.
    turn_token_warn: int = 0
    # settings.pending_ledger. False drops the cross-turn ledger chain from
    # this bot's turns (guard/pending_ledger); the same-turn blocks stay.
    pending_ledger: bool = True
    # settings.payment_guard as the JSON the hooks read; "" passes nothing.
    payment_guard_env: str = ""
    auto_resume: AutoResume | None = None
    request_timeout_sec: float = 900
    # Read every turn, so the retrieval block can be switched off without a
    # restart. None never retrieves.
    retrieval_config: Callable[[], RetrievalConfig] | None = None
    # settings.greeting_fast_path: answers a greeting-only owner DM (core/greeting). None keeps the usual path.
    greeting: Callable[[str], EngineResponse] | None = None
    # settings.figurative_after_post: the figurative check runs after the
    # post and fixes the message in place. None keeps it in the guards.
    post_corrector: FigurativeGuard | None = None
    # settings.figurative_in_stop_hook: per-turn env that has the Stop hook
    # run the figurative corrector beside verify (guard/figurative.
    # Precompute). Returns {} for a turn the check does not apply to.
    figurative_env: Callable[[ChannelConfig | None], Mapping[str, str]] | None = None


@dataclass(frozen=True, kw_only=True)
class PipelineCore:
    access_policy: AccessPolicyPort
    transcript_builder: TranscriptPort
    prompt_composer: PromptComposer
    session_manager: SessionManager
    engine: Engine
    # Not the raw runner — calling EngineRunner.run() directly would skip
    # FallbackEngine.run(), so a usage-limit hit wouldn't trigger the fallback switch.
    invoker: EngineInvoker
    guard_pipeline: GuardPipeline
    publisher: PublisherPort
    audit: AuditPort
    channels: ChannelLookupPort
    reactions: ReactionPort | None = None


@dataclass(frozen=True, kw_only=True)
class ProfileFacts:
    default_workdir: Path
    # Lighter work directory for non-owner turns in a light_context channel.
    # None leaves the feature off and every turn uses default_workdir.
    light_workdir: Path | None = None
    readable_dirs: tuple[Path, ...] = ()
    owner_user_id: str = ""
    co_owner_user_ids: frozenset[str] = frozenset()
    # Names people call this bot, and names of other bots. Both come from the
    # profile; the shadow router and the handoff claim check read them.
    call_names: Sequence[str] = ()
    other_bot_names: Sequence[str] = ()
    # True makes every owner turn end with the elapsed-time line.
    owner_elapsed_footer: bool = False
    # Fixed per profile: the apply-request marker path and launchd labels
    # the self-restart guard reads. None leaves the guard pathless.
    restart_env: Mapping[str, str] | None = None
    # Where running jobs' steering inboxes live. None keeps mid-turn steering off.
    steering_dir: Path | None = None


@dataclass(frozen=True, kw_only=True)
class Seams:
    now: Callable[[], float] = time.time
    monotonic: Callable[[], float] = time.monotonic
    # Injected so a test can state the name instead of matching a uuid.
    new_run_id: Callable[[], str] = lambda: uuid.uuid4().hex[:12]
    # Its own generator: run_id names a result file and is re-minted for the
    # retry, so sharing one source would tie the two lifetimes together.
    new_request_id: Callable[[], str] = lambda: uuid.uuid4().hex[:12]
    # Runs the after-post correction. Injected so a test runs it inline.
    spawn: Callable[[Callable[[], None]], None] | None = None
