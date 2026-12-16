"""Builds the full object graph for one Profile. Every component here takes
its collaborators via constructor injection, assembled in one place.

ingress() and worker() run as separate processes sharing one DB, so a slow
engine call can't block event intake.

Construction is lazy and cached — recreating a component on each call would
split the object that registered handlers from the one holding the
connection, so events would arrive but nothing would handle them.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar, cast

from ..admin.admission import AdminAdmission
from ..admin.command import AdminContext
from ..admin.defaults import default_admin_commands
from ..admin.router import AdminRouter
from ..auth.delegation import DelegationLedger, DelegationRecorder
from ..auth.execution_policy import ExecutionPolicy
from ..auth.policy import DEFAULT_EFFORT, AccessPolicy
from ..auth.principal import Principal, TrustLevel
from ..auth.tools import ToolPolicy
from ..config.channel import (
    ChannelConfig,
    ChannelRegistry,
    channel_is_rich,
)
from ..config.channel import channel_slug as slug_for
from ..config.operator_mcp import owner_mcp_tool_patterns
from ..config.profile import EngineSpec, Profile
from ..config.settings import RuntimeSettings, retrieval_config_from
from ..config.slug_migration import SLUG_MIGRATION_LOCK, ChannelSlugMigrator
from ..dm.service import DmReplyService
from ..engine.base import CallOrigin, Engine, EngineRequest, EngineResponse
from ..engine.claude_accounts import rotating_runner
from ..engine.registry import EngineRegistry, default_registry
from ..engine.runner import (
    DirectInvoker,
    EngineInvoker,
    EngineRunner,
    FallbackEngine,
    FallbackInvoker,
)
from ..engine.switcher import EngineSwitcher
from ..engine.tool_selection import ToolSelection
from ..engine.transcript import (
    BlockedToolCall,
    SessionTranscriptReader,
    TranscriptReaderRegistry,
)
from ..guard import plan_start
from ..guard.base import OutputGuard
from ..guard.dropline import ConfiguredLineDropGuard
from ..guard.figurative import MIN_CHARS_ENV as FIGURATIVE_MIN_CHARS_ENV
from ..guard.figurative import MODE_ENV as FIGURATIVE_MODE_ENV
from ..guard.figurative import MODEL_ENV as FIGURATIVE_MODEL_ENV
from ..guard.figurative import OUT_ENV as FIGURATIVE_OUT_ENV
from ..guard.figurative import TIMEOUT_ENV as FIGURATIVE_TIMEOUT_ENV
from ..guard.figurative import FigurativeGuard, is_chat_channel
from ..guard.lineref import BareLineRefGuard
from ..guard.mentions import (
    AddresseeGuard,
    BotMentionGuard,
    HumanMentionGuard,
    PeerExchangeLimiter,
    PlainMentionGuard,
)
from ..guard.pipeline import GuardPipeline
from ..guard.rewrite import RewriteLossGuard
from ..guard.watch import WatchPromiseGuard
from ..jobs.heartbeat import WorkerHeartbeat
from ..jobs.queue import SqliteJobQueue
from ..learning.batch import LearningBatch
from ..learning.gate import GatePolicy
from ..learning.progress import ProgressStore
from ..learning.proposal import ProposalStore
from ..learning.schedule import DailyBatchSchedule
from ..observability.app_snapshot import ApplicationSnapshotSource
from ..observability.audit import AuditLog
from ..observability.blocked_selfheal import (
    OFF_ENV as BLOCKED_SELFHEAL_OFF_ENV,
)
from ..observability.blocked_selfheal import BlockedToolSelfHeal, HealOutcome
from ..observability.command_fail_notify import CommandFailNotifier
from ..observability.guard_deny_notify import GuardDenyNotifier
from ..observability.langfuse_trace import DEFAULT_QUERY_COMMAND, LangfuseTraceReader
from ..observability.model_cost import record_engine_spend
from ..observability.notices import NoticeCatalog
from ..observability.progress import ProgressCoordinator
from ..observability.request_timing import RequestTimingCalculator
from ..observability.response_archive import ResponseArchive
from ..observability.slow_report import (
    ElapsedDiagnostician,
    SessionContextCalculator,
    SlowReportFormatter,
    SlowRequestReporter,
    TimeBreakdownCalculator,
    UsageRowBuilder,
)
from ..observability.state_snapshot import StateSnapshotBuilder, StateSnapshotWriter
from ..observability.stream_breakdown import StreamBreakdownCalculator
from ..plugin.airflow import AirflowPlugin
from ..plugin.base import BotPlugin
from ..plugin.hooks import (
    background_runners,
    event_callbacks,
)
from ..plugin.loader import PluginLoader
from ..plugin.peer import PeerRecoveryPlugin
from ..prompt.composer import PromptComposer, SystemPromptComposer
from ..prompt.flow_sections import FlowSection, MainAckSection
from ..prompt.knowledge import KnowledgeLoader
from ..prompt.library import PromptLibrary
from ..prompt.linked_threads import LinkedThreadNote
from ..prompt.retrieval import RetrievalConfig
from ..prompt.sections import (
    DEFAULT_PROMPT,
    AdvisorSection,
    AskerSection,
    AskSection,
    AttachmentSection,
    AuthoritySection,
    CacheBoundarySection,
    ChannelModeSection,
    CompositionContext,
    GoalSection,
    KnowledgeSection,
    MemoryPathSection,
    OwnerNoteSection,
    ParallelToolCallsSection,
    PersonaSection,
    PresentPeopleSection,
    PromptSection,
    ReviewFormatSection,
    RosterSection,
    SelfConfigSection,
    SensitiveGuardSection,
    SilenceRuleSection,
    SlackFormatSection,
    ThreadCoordsSection,
    TrustedSection,
    TurnTierSection,
    WatchBackgroundSection,
    WatchSection,
    WorkStyleSection,
    mode_prompt_names,
)
from ..reliability.catchup import CatchupService
from ..reliability.channel_join import join_registered_channels
from ..reliability.connection import ConnectionCatchupCoordinator
from ..reliability.dedup import DeduplicationTracker
from ..reliability.health import HealthMonitor, SelfRestarter, SocketErrorWatch
from ..reliability.outage import NetworkOutageEscalation, OutageTracker
from ..reliability.pending_report import PendingReportStore
from ..reliability.restart import APPLY_HOLD_MAX_SEC, ApplyRequest, ApplyRequestWatch
from ..reliability.startup import StartupCatchup
from ..reliability.watchjobs import WatchJob, WatchJobQueue
from ..reliability.watchresult import WatchOutcome, WatchResultReader
from ..reliability.watchrunner import (
    WatchJobChecker,
)
from ..render.blocks import BlockBuilder
from ..render.markdown import MarkdownConverter
from ..render.splitter import ContentSplitter
from ..render.verifier import SplitVerifier
from ..review.base import ReviewTask
from ..review.engine_adapter import ReviewEngineCaller
from ..review.ledger import ReviewLedger
from ..review.stale_reporter import StaleReviewReporter
from ..session.awaiting import SqliteAwaitingStore
from ..session.manager import SessionManager
from ..session.store import SqliteSessionStore
from ..shadow.service import ShadowPlugin, ShadowService, TurnResult, shadow_pairs, tool_calls_in
from ..shadow.store import ShadowStore
from ..slack.assistant import DEFAULT_GREETING, AssistantPanel
from ..slack.attachments import AttachmentStore, DownloadResult
from ..slack.channel_names import ChannelNameResolver
from ..slack.credentials import CredentialResolver, owner_session_client, resolver_for
from ..slack.download import HttpDownloader
from ..slack.gate import ResponseGate
from ..slack.gateway import SlackGateway
from ..slack.generated_images import SlackGeneratedImagePoster
from ..slack.history import HistoryReader
from ..slack.history_port import SlackHistoryPort
from ..slack.identity import BotIdentity, SlackBotIdentity
from ..slack.late_addendum import LateAddendumChecker, ThreadConsumption
from ..slack.linked_threads import LinkedThreadReader
from ..slack.listener import EventListener
from ..slack.mentions import SelfMentionStripper
from ..slack.names import BotUserResolver, DisplayNameResolver, UserGroupNameResolver, UserNamer
from ..slack.origin_alive import SlackOriginAliveChecker
from ..slack.owner_only_audit import OwnerOnlyChannelAudit
from ..slack.participants import ThreadParticipants
from ..slack.progress import (
    FallbackProgressSink,
    SlackAgentStatusProgressSink,
    SlackProgressSink,
    SlackTaskCardProgressSink,
)
from ..slack.publisher import MessagePublisher
from ..slack.reactions import (
    ReactionMarker,
)
from ..slack.review_ports import (
    SlackPermalinks,
)
from ..slack.roster import RosterBuilder
from ..slack.thread_activity import SlackThreadActivity
from ..slack.tool_post import SlackToolPostMerger
from ..slack.transcribe import Transcriber
from ..slack.transcript import TranscriptBuilder
from ..slack.web_client import web_client
from ..storage.admin_claims import AdminClaims
from ..storage.connection_epochs import SqliteConnectionEpochs
from ..storage.database import Database
from ..welcome.plugin import WelcomePlugin
from ..welcome.service import WelcomeService
from ..welcome.store import WelcomeStore
from .access import RequestAccess
from .context import RequestContext
from .errors import AgentError
from .ingress import IngressService
from .lifecycle import InflightCounter, InflightRegistry
from .periodic import PeriodicRunner
from .pipeline import RequestPipeline
from .services import ServiceGroup
from .slots import ConcurrencySlots, FileSlots
from .spawn import ThreadTaskSpawner
from .sweeplog import SweepLog
from .thread_ledger import ThreadLedger
from .timezones import KST
from .unregistered import UnregisteredNoticeLog
from .usage_check import UsageCheck, run_command
from .wiring.catchup import CatchupWiring
from .wiring.dm import DmWiring
from .wiring.learning import LearningWiring
from .wiring.review import ReviewWiring
from .wiring.watch import WatchWiring
from .worker import Worker

log = logging.getLogger(__name__)

_T = TypeVar("_T")

# Common knowledge files (prompt/knowledge.py's `_*.md` convention) named
# after one of these load on every request, regardless of whether the
# request's words match that file's own `when:` trigger. Empty by default —
# this is the common skeleton only; which skills (if any) get standing
# clearance is organisation configuration, not repo content.
ALWAYS_SKILLS: tuple[str, ...] = ()

# Loggers whose socket-connection warnings the connection watch attaches to.
SOCKET_LOGGERS: tuple[str, ...] = ("slack_sdk.socket_mode", "slack_bolt")
# Delays the first usage check so one sample is stored before any judgement.
USAGE_CHECK_FIRST_DELAY_SEC = 60.0


class Application:
    """Builds and wires every component that makes up one bot."""

    def __init__(
        self,
        profile: Profile,
        client: Any,
        *,
        settings: RuntimeSettings | None = None,
        plugins: Sequence[BotPlugin] | None = None,
        database: Database | None = None,
        engine_registry: EngineRegistry | None = None,
        transcript_readers: TranscriptReaderRegistry | None = None,
        token_provider: Any = None,
        clock: Callable[[], float] = time.monotonic,
        owner_client: Any = None,
    ) -> None:
        self._profile = profile
        self._client = client
        # The owner's user-session client, used only to pre-read links on owner turns.
        self._owner_client = owner_client
        self._owner_channel_name_resolver: ChannelNameResolver | None = None
        # injected so tests can control identity-refresh timing
        self._clock = clock
        profile.paths.ensure()

        base = settings or RuntimeSettings()
        self._settings = base.override(profile.settings_override)
        self._retrieval_block: tuple[int, Mapping[str, Any]] | None = None

        self._plugins = tuple(plugins) if plugins is not None else self._load_plugins()
        self._warn_unloaded_bundled_plugins()
        self._token_provider = token_provider or (lambda: "")

        self._database = database or Database(profile.paths.database)
        self._database.migrate()

        self._registry = engine_registry or self._default_registry()
        # Register plugin engines even when the registry was supplied
        # externally — passing in plugins implies wanting their engines available.
        for plugin in self._plugins:
            for engine_class in plugin.engines():
                self._registry.register(engine_class)

        self._channels = ChannelRegistry(
            profile.paths.channels,
            on_slug_change=ChannelSlugMigrator(
                file_dirs=(profile.paths.knowledge, profile.paths.learned),
                tree_roots=(profile.paths.responses,),
                lock_path=profile.paths.root / SLUG_MIGRATION_LOCK,
            ).migrate,
        )
        self._names = DisplayNameResolver(client)
        self._user_namer: UserNamer | None = None
        self._group_names = UserGroupNameResolver(client)
        self._bot_users = BotUserResolver(client)
        # One bot-to-bot cap for the listener and catch-up; two counters would
        # let catch-up answer a mention the live path capped.
        # channels.json peer_turn_limit overrides the cap per channel, or 0 turns it off.
        self._peer_exchange = PeerExchangeLimiter(
            limit_for=lambda ch: getattr(self._channels.get(ch), "peer_turn_limit", None),
        )
        self._channel_name_resolver: ChannelNameResolver | None = None
        self._usage_check_run = run_command
        self._notices = NoticeCatalog()
        # Pre-send recheck and the send queue must see the same consumption
        # record, or the recheck absorbs a message the queue then resends.
        self.consumption = ThreadConsumption()
        # Worker and the state snapshot must share this counter, or the
        # state file always reports 0 in-flight.
        self.inflight = InflightCounter()
        # Worker records each handling request here and the state snapshot
        # reads it, so an operator can see what is in flight. Shared
        # for the same reason as the counter above.
        self.active_inflight = InflightRegistry()
        self._started_at = time.time()
        self._shutting_down = False

        self._engine: Engine | None = None
        self._gateway: SlackGateway | None = None
        self._ingress: IngressService | None = None
        self._dm_reply: DmReplyService | None = None
        self._admin: AdminAdmission | None = None
        self._admin_claims: AdminClaims | None = None
        self._pipeline: RequestPipeline | None = None
        self._access_policy: AccessPolicy | None = None
        self._execution_policy: ExecutionPolicy | None = None
        self._tool_policy: ToolPolicy | None = None
        self._audit: AuditLog | None = None
        self._owner_dm_channel = ""
        self._queue: SqliteJobQueue | None = None
        self._reactions: ReactionMarker | None = None
        self._publisher: MessagePublisher | None = None
        self._review_tasks: dict[str, ReviewTask] | None = None
        self._welcome: WelcomePlugin | None = None
        self._welcome_service: WelcomeService | None = None
        self._welcome_caller: ReviewEngineCaller | None = None
        self._identity: SlackBotIdentity | None = None
        self._roster_builder: RosterBuilder | None = None
        self._roster_refresher: PeriodicRunner | None = None
        self._connection_watch: SocketErrorWatch | None = None
        self._health_runner: PeriodicRunner | None = None
        # Held for the life of the process: rebuilt per sweep, each log would restart
        # its streak and total every time.
        self._job_purge_log = SweepLog("끝난 작업")
        self._epoch_purge_log = SweepLog("끝난 연결 세대")
        self._admin_claim_purge_log = SweepLog("끝난 관리 명령 점유")
        self._watch_result_log = SweepLog("감시 결과 파일")
        self._attachment_log = SweepLog("첨부")
        self._attachments: AttachmentStore | None = None
        self._response_archive: ResponseArchive | None = None
        self._progress: ProgressCoordinator | None = None
        self._learning_batch: LearningBatch | None = None
        self._proposals: ProposalStore | None = None
        self._learning_progress: ProgressStore | None = None
        self._catchup_service: CatchupService | None = None
        self._pending_report: PendingReportStore | None = None
        self._review_ledger_instance: ReviewLedger | None = None
        self._outage_tracker: OutageTracker | None = None
        # Decides when a sustained Slack-API outage is long enough to read as a
        # network-level (DNS/Wi-Fi) problem below the socket, so the recovery
        # report can say so. Stateless, so a single shared instance.
        self._network_escalation = NetworkOutageEscalation()
        self._connection_epochs: SqliteConnectionEpochs | None = None
        self._transcript_reader_cache: dict[str, SessionTranscriptReader] = {}
        self._transcript_readers = transcript_readers or TranscriptReaderRegistry()
        self._invoker: EngineInvoker | None = None
        self._watch_jobs: WatchJobQueue | None = None
        self._watch_results: WatchResultReader | None = None
        self._closed = False
        # One reentrant lock for every lazy build: builders call other getters,
        # and per-component locks taken in different orders would deadlock.
        self._build_lock = threading.RLock()
        self._watch = WatchWiring(self)
        self._learning = LearningWiring(self)
        self._dm = DmWiring(self)
        self._review = ReviewWiring(self)
        self._catchup_wiring = CatchupWiring(self)

    def _once(self, attr: str, build: Callable[[], _T]) -> _T:
        """The cached component in `attr`, built at most once even when
        several threads ask for it first at the same time."""
        value = getattr(self, attr)
        if value is not None:
            return cast(_T, value)
        with self._build_lock:
            value = getattr(self, attr)
            if value is None:
                value = build()
                setattr(self, attr, value)
            return cast(_T, value)

    @classmethod
    def from_profile(
        cls,
        profile: Profile,
        client: Any | None = None,
        env: Mapping[str, str] | None = None,
        resolver: CredentialResolver | None = None,
        **kwargs: Any,
    ) -> Application:
        """Creates the Slack client here; tests bypass this constructor path.

        The caller passes its own resolver when it already read a token: each
        resolver caches the credentials file separately, so building a second
        one lets the two tokens come from different versions of it.
        """
        resolver = resolver or resolver_for(profile, env=env)
        if client is None:
            client = web_client(resolver.bot_token())
        kwargs.setdefault("token_provider", resolver.bot_token)
        if "owner_client" not in kwargs:
            kwargs["owner_client"] = owner_session_client(
                resolver, owner_user_id=profile.owner_user_id
            )
        return cls(profile, client, **kwargs)

    def bot_token(self) -> str:
        return str(self._token_provider())

    def _load_plugins(self) -> tuple[BotPlugin, ...]:
        if not self._profile.plugins:
            return ()
        result = PluginLoader().load(self._profile.plugins, self._profile)
        for failure in result.failures:
            log.error("플러그인을 읽지 못했다: %s (%s)", failure.module_path, failure.reason)
        return result.plugins

    def _warn_unloaded_bundled_plugins(self) -> None:
        """A profile key whose prompt note lives in a bundled plugin the
        profile did not list: the feature's grants still apply, but the turn
        is never told how to use them."""
        loaded = {plugin.name for plugin in self._plugins}
        for key, configured, plugin in (
            ("airflow_ctl", self._profile.airflow_ctl is not None, AirflowPlugin),
            ("peer", self._profile.peer is not None, PeerRecoveryPlugin),
        ):
            if configured and plugin.name not in loaded:
                log.warning(
                    "프로필에 %s 가 있지만 plugins 에 %s 가 없어 그 안내가 프롬프트에 실리지 않는다",
                    key, plugin.__module__,
                )

    @staticmethod
    def _default_registry() -> EngineRegistry:
        return default_registry()

    @property
    def engine_registry(self) -> EngineRegistry:
        return self._registry

    @property
    def profile(self) -> Profile:
        return self._profile

    @property
    def client(self) -> Any:
        return self._client

    @property
    def settings(self) -> RuntimeSettings:
        return self._settings

    @property
    def database(self) -> Database:
        return self._database

    @property
    def channels(self) -> ChannelRegistry:
        return self._channels

    @property
    def names(self) -> DisplayNameResolver:
        return self._names

    @property
    def plugins(self) -> tuple[BotPlugin, ...]:
        return self._plugins

    def channel_ids(self) -> list[str]:
        return list(self._channels.all())

    @property
    def engine(self) -> Engine:
        """Wraps the primary engine in a FallbackEngine when a fallback is configured.

        The invoker is built in the same step, so the two always pair up."""
        return self._once("_engine", self._build_engine)

    def _build_engine(self) -> Engine:
        primary = self._registry.create(
            self._profile.primary_engine.type, self._profile, self._settings
        )
        fallback_spec = self._profile.fallback_engine
        runner = self.engine_runner
        notify = self._notify_owner if self._profile.owner_user_id else None
        if fallback_spec is None:
            self._invoker = DirectInvoker(runner, primary, notify=notify)
            return primary
        secondary = self._registry.create(fallback_spec.type, self._profile, self._settings)
        fallback = FallbackEngine(
            primary,
            secondary,
            EngineSwitcher(self._profile.paths.engine_state),
            rotating_runner(runner, primary, self._profile),
            # With no owner configured only the notice is skipped; the switch still happens.
            notify=notify,
        )
        # Passing the runner directly would bypass this class's fallback-switch logic.
        self._invoker = FallbackInvoker(fallback)
        return fallback

    @property
    def engine_invoker(self) -> EngineInvoker:
        """One step of engine execution; callers don't need to know whether a fallback is active."""
        if self._invoker is None:
            # building the engine builds its invoker
            _ = self.engine
        assert self._invoker is not None
        return self._invoker

    @property
    def engine_runner(self) -> EngineRunner:
        """No policy is pinned here: the runner asks each Engine for its own, so a
        fallback turn runs under the secondary's home rather than the primary's.
        """
        return EngineRunner(self._settings, audit=self.audit(), manifest_dir=self._profile.state_dir / "system-prompts")

    @property
    def execution_policy(self) -> ExecutionPolicy:
        """One answer to 'what must the engine guarantee' for every caller
        that builds an EngineRequest outside the pipeline."""
        def build() -> ExecutionPolicy:
            return ExecutionPolicy()

        return self._once("_execution_policy", build)

    @property
    def access_policy(self) -> AccessPolicy:
        def build() -> AccessPolicy:
            extensions = [e for p in self._plugins for e in p.access_extensions()]
            ledger_path = self._profile.delegation_ledger
            delegation = (
                DelegationLedger(
                    ledger_path,
                    self_user_id=lambda: self.identity.user_id,
                    own_name=self._profile.name,
                    delegator=self._profile.delegation_by,
                    reply_origin=(
                        self._profile.delegation_record
                        if self._profile.delegation_reply_only else None
                    ),
                )
                if ledger_path is not None else None
            )
            return AccessPolicy(
                self._profile, self._channels, extensions, delegation=delegation,
            )

        return self._once("_access_policy", build)

    @property
    def readable_dirs(self) -> tuple[Path, ...]:
        """Directories every engine call may read. One place so the watch
        check and the normal path cannot drift apart.

        attach_dir is deliberately not here: it holds every conversation's
        saved files under one root, so listing it would let one request's
        engine browse every other conversation's attachments. The pipeline
        adds only the specific subdirectory a request's own files live in."""
        return (
            self._profile.paths.persona,
            self._profile.paths.prompts,
            self._profile.paths.watch_out,
            *self._profile.extra_readable_dirs,
        )

    def tool_policy(self) -> ToolPolicy:
        def build() -> ToolPolicy:
            extensions = [e for p in self._plugins for e in p.access_extensions()]
            return ToolPolicy(
                self._settings.base_tools,
                self._settings.owner_tools + owner_mcp_tool_patterns(self._profile.mcp_servers),
                extensions,
                channel_tools=self.access_policy.channel_tools_for,
                always_skills=self._settings.always_skills or ALWAYS_SKILLS,
                operator_level=self.access_policy.operator_level,
                operator_tools=self._settings.operator_tools,
                readonly_tools=self._settings.readonly_tools,
            )

        return self._once("_tool_policy", build)

    def _prompt_sections(self) -> list[PromptSection]:
        # Sections whose text depends only on the channel and the speaker's
        # tier go before CacheBoundarySection; the ones carrying per-turn
        # values (tier reach, watch run id, speaker name, people, thread_ts,
        # attachments) go after it. The prompt cache reuses the longest
        # identical prefix. Knowledge is split the same way: documents every
        # turn carries go early, the ones a request's `when:` words picked go
        # last. Plugin sections follow all of these.
        sections: list[PromptSection] = [
            PersonaSection(),
            KnowledgeSection(part="fixed"),
            RosterSection(self._profile.roster_file),
            ChannelModeSection(mode_prompt_names(), default_prompt=DEFAULT_PROMPT),
            OwnerNoteSection(),
            GoalSection(),
            SelfConfigSection(self._profile, model_id_note=self._primary_engine_class().model_id_note),
            MemoryPathSection(self._profile),
            SlackFormatSection(),
            ReviewFormatSection(),
            TrustedSection(),
            SensitiveGuardSection(),
            AuthoritySection(),
            AdvisorSection(),
            AskSection(),
            WorkStyleSection(),
            ParallelToolCallsSection(),
            FlowSection(enabled=self._settings.plan_flow),
            MainAckSection(enabled=self._settings.main_ack),
            WatchSection(),
            CacheBoundarySection(enabled=self._settings.system_prompt_split),
            # The tier note's reach follows the tools this message unlocked.
            TurnTierSection(),
            WatchBackgroundSection(),
            AskerSection(peer_bot_ids=self._profile.controller_user_ids),
            PresentPeopleSection(),
            ThreadCoordsSection(),
            AttachmentSection(),
            SilenceRuleSection(),
            # Documents picked by this request's `when:` words, last.
            KnowledgeSection(part="selected"),
        ]
        sections.extend(s for p in self._plugins for s in p.prompt_sections())
        return sections

    def _prompt_library(self) -> PromptLibrary:
        """The library every engine-facing guide reads, so a profile file's
        slots are filled the same way on the channel and the DM path."""
        placeholders = {"OWNER_MENTION": f"<@{self._profile.owner_user_id}>"}
        # The Airflow control tool is an org-specific path, so it comes from
        # the profile.
        if self._profile.airflow_ctl is not None:
            placeholders["AIRFLOW_CTL"] = str(self._profile.airflow_ctl)
        return PromptLibrary(
            self._profile.paths.prompts, placeholders=placeholders,
            file_placeholders=("NEVER_DISCLOSE",),
        )

    def _composer(self) -> PromptComposer:
        paths = self._profile.paths
        library = self._prompt_library()
        knowledge = KnowledgeLoader(
            paths.persona / "PERSONA.md", paths.knowledge,
            domain_file=self._profile.domain_file, learned_dir=paths.learned,
            local_dir=paths.local,
            always_skills=self._settings.always_skills or ALWAYS_SKILLS,
            wiki_dir=paths.wiki,
        )
        return SystemPromptComposer(
            library, knowledge, self._prompt_sections(),
            budget_bytes=self._settings.system_prompt_budget_bytes,
        )

    def _retrieval_config(self) -> RetrievalConfig:
        """Re-read from the profile file when it changes, so the block can be
        turned off without a restart. A block missing from a readable file
        means off."""
        source = self._profile.source_file
        if source is None:
            return self._settings.retrieval_config()
        try:
            mtime = source.stat().st_mtime_ns
            if self._retrieval_block is None or self._retrieval_block[0] != mtime:
                data = json.loads(source.read_text(encoding="utf-8"))
                block = (data.get("settings") or {}).get("retrieval") or {}
                self._retrieval_block = (mtime, block if isinstance(block, Mapping) else {})
        except (OSError, ValueError, AttributeError):
            log.warning("프로필의 retrieval 설정을 다시 읽지 못했다. 시작 때 값을 쓴다", exc_info=True)
            return self._settings.retrieval_config()
        return retrieval_config_from(self._retrieval_block[1])

    def _bot_mentions_allowed(self, channel: str) -> bool:
        """Read per request, not captured at build time, so turning the key on
        in channels.json applies without a restart like every other key."""
        config = self._channels.get(channel)
        return bool(config and config.bot_mentions)

    def _figurative_env(self, config: ChannelConfig | None) -> dict[str, str]:
        """Per-turn env for the Stop hook's figurative precompute
        (guard/figurative.Precompute). A fresh file path each turn: the guard
        reads and removes it, so no turn sees another turn's verdict."""
        out = Path(tempfile.gettempdir()) / "sca-figurative" / f"{uuid.uuid4().hex}.json"
        return {
            FIGURATIVE_OUT_ENV: str(out),
            FIGURATIVE_MODE_ENV: "chat" if is_chat_channel(config) else "work",
            FIGURATIVE_MIN_CHARS_ENV: str(self._settings.figurative_min_chars),
            FIGURATIVE_MODEL_ENV: self._settings.figurative_model,
            FIGURATIVE_TIMEOUT_ENV: str(self._settings.figurative_timeout_sec),
        }

    def _is_chat_channel(self, channel: str) -> bool:
        """Read per request, like `_bot_mentions_allowed`."""
        return is_chat_channel(self._channels.get(channel))

    def _is_bot_or_peer(self, user_id: str) -> bool:
        """A controller is a bot even when users_info fails. Both mention
        guards read this one verdict, so a peer that AddresseeGuard keeps at
        the head has already been through BotMentionGuard's channel check."""
        return user_id in self._profile.controller_user_ids or self._bot_users.is_bot(user_id)

    def _guards(self) -> GuardPipeline:
        guards: list[OutputGuard] = [
            PlainMentionGuard(),
            # Before AddresseeGuard: in a channel without `bot_mentions` a bot
            # mention at the head becomes a name here, so AddresseeGuard's
            # bot exception never lets one through that this guard would cut.
            BotMentionGuard(
                is_bot=self._is_bot_or_peer,
                display_name=self._names.resolve,
                allowed_in=self._bot_mentions_allowed,
                # A chat channel keeps a bot mention the request asked for.
                requested_only_in=self._is_chat_channel,
            ),
            AddresseeGuard(is_bot=self._is_bot_or_peer),
            # After AddresseeGuard so a wrong head is deleted first; what is
            # left of a person's mention becomes a plain name that notifies nobody.
            HumanMentionGuard(
                is_bot=self._is_bot_or_peer, display_name=self._names.resolve
            ),
            # Before WatchPromiseGuard: its rerun comes back with the draft's
            # `[[WATCH]]` tag still attached, so the watch is read off the
            # rewritten body on the second pass instead of being stripped
            # from a draft that never goes out.
            BareLineRefGuard(),
            WatchPromiseGuard(),
            RewriteLossGuard(self._settings),
            # safe to always include — a no-op when the drop-line list is empty
            ConfiguredLineDropGuard(self._settings),
        ]
        if not self._settings.figurative_after_post:
            # Last of the built-ins so it sees the body the other guards
            # settled on; a no-op unless `figurative_check` is on.
            guards.append(FigurativeGuard(self._settings, is_chat=self._is_chat_channel))
        guards.extend(g for p in self._plugins for g in p.output_guards())
        return GuardPipeline(guards)

    def gateway(self) -> SlackGateway:
        def build() -> SlackGateway:
            gateway = SlackGateway(
                self._client,
                profile_name=self._profile.name,
                # Without this the worker never learns about a reconnect,
                # since only this process holds the socket.
                epoch_recorder=self.connection_epochs(),
            )
            if self._settings.secure_input and self._profile.owner_user_id:
                from ..slack.secure_input import SecureInput

                gateway.set_interactive_handler(
                    SecureInput(
                        self._client,
                        self._profile.owner_user_id,
                        on_saved=lambda event: gateway.dispatch("app_mention", event),
                        bot_user_id=lambda: self.identity.user_id,
                        keychain_prefix=self._profile.name,
                    ).handle
                )
            return gateway

        return self._once("_gateway", build)

    def restart_guard_env(self) -> dict[str, str]:
        """What the self-restart guard needs to send a turn to the marker:
        this profile's apply-request path and the launchd labels of its own
        services. Without it the guard's hint carries no path to write to."""
        request, _running = self._profile.paths.apply_requests
        return {
            "RESTART_GUARD_MARKER": str(request),
            # The base label is a prefix of every service label, so a kill
            # naming any of them (or the job family) is caught.
            "RESTART_GUARD_LABELS": self._profile.launch_label,
            # Exact service labels: launchctl is denied only against these, so
            # a turn can still register or kick its own side jobs
            # (local.deagent.autoupdate).
            "RESTART_GUARD_SERVICES": ",".join(
                f"{self._profile.launch_label}.{svc}" for svc in ("worker", "ingress")
            ),
        }

    def reactions(self) -> ReactionMarker:
        def build() -> ReactionMarker:
            return ReactionMarker(self._client)

        return self._once("_reactions", build)

    def audit(self) -> AuditLog:
        """One instance shared by the pipeline and the publisher. Separate
        instances would split the same run across two jsonl handles."""
        def build() -> AuditLog:
            return AuditLog(self._database, self._profile.paths.audit_log)

        return self._once("_audit", build)

    def publisher(self) -> MessagePublisher:
        def build() -> MessagePublisher:
            blocks = BlockBuilder(self._profile.display_name)
            return MessagePublisher(
                client=self._client,
                settings=self._settings,
                markdown=MarkdownConverter(),
                splitter=ContentSplitter(self._settings, blocks),
                verifier=SplitVerifier(self._settings),
                blocks=blocks,
                bot_display_name=self._profile.display_name,
                audit=self.audit().record,
                backup_dir=self._profile.paths.format_originals,
            )

        return self._once("_publisher", build)

    def progress(self) -> ProgressCoordinator:
        """Progress display, built for every bot. Which channels actually get
        one is the `progress` flag in channels.json, read per request.

        The task card is primary and the rewrite sink is the fallback, so a
        workspace that rejects task_card still gets the plain step lines."""
        def build() -> ProgressCoordinator:
            return ProgressCoordinator(
                settings=self._settings,
                sink_factory=lambda channel, thread_ts, _user: FallbackProgressSink(
                    lambda: SlackAgentStatusProgressSink(self._client, channel, thread_ts),
                    lambda: FallbackProgressSink(
                        # A finished card left above the answer reads as a second
                        # answer, so it is removed and only the reply stays.
                        lambda: SlackTaskCardProgressSink(
                            self._client, channel, thread_ts, self._profile.display_name,
                            keep_on_close=False,
                        ),
                        lambda: SlackProgressSink(
                            self._client, channel, thread_ts, self._profile.display_name,
                        ),
                    ),
                ),
                log_dir=self._profile.paths.progress,
                audit=self.audit().record,
            )

        return self._once("_progress", build)

    def user_namer(self) -> UserNamer:
        """What to call a user id. Every place that shows a name shares this
        one object, so the same person cannot appear under two names in one
        transcript.

        The bot user ID it compares against is read per call, not here --
        resolving it during assembly would make wiring alone call Slack.
        """
        def build() -> UserNamer:
            return UserNamer(
                self._names,
                identity=self.identity,
                bot_display_name=self._profile.display_name,
                owner_user_id=self._profile.owner_user_id,
            )

        return self._once("_user_namer", build)

    def _transcript_builder(self, client: Any = None) -> TranscriptBuilder:
        return TranscriptBuilder(
            client=self._client if client is None else client,
            settings=self._settings,
            notices=self._notices,
            name_resolver=self.user_namer(),
            group_resolver=self._group_names,
            identity=self.identity,
            bot_display_name=self._profile.display_name,
            owner_user_id=self._profile.owner_user_id,
        )

    def _late_addendum(self) -> LateAddendumChecker:
        # reuses the shared history adapter so history-fetch rate limiting stays centralized
        return LateAddendumChecker(
            self._history_port(),
            self._notices,
            self.user_namer(),
            self._settings,
            identity=self.identity,
            bot_display_name=self._profile.display_name,
            owner_user_id=self._profile.owner_user_id,
            group_resolver=self._group_names,
        )

    def _participants(self) -> ThreadParticipants:
        """Shares the _history_port adapter so history-fetch rate limiting stays
        centralized — otherwise Slack can start returning empty results.
        """
        return ThreadParticipants(
            self._history_port(),
            self.user_namer(),
            self.identity.user_id,
            limit=self._settings.history_max_msgs,
            group_resolver=self._group_names.resolve,
        )

    def _linked_threads(self) -> LinkedThreadNote:
        """Reuses _transcript_builder so a linked thread is formatted exactly
        like the current one — a second formatter here would drift.
        """
        owner_transcript = owner_names = None
        if self._owner_client is not None:
            owner_client = self._owner_client
            owner_transcript = self._transcript_builder(owner_client)
            owner_names = self._once(
                "_owner_channel_name_resolver",
                lambda: ChannelNameResolver(owner_client, self._channel_display_name),
            )
        return LinkedThreadNote(
            LinkedThreadReader(
                self._transcript_builder(),
                self._channel_names(),
                max_links=self._settings.linked_thread_max,
                owner_transcript=owner_transcript,
                owner_channel_name=owner_names,
            ),
            max_chars=self._settings.linked_thread_note_max_chars,
        )

    def _channel_display_name(self, channel: str) -> str:
        config = self._channels.get(channel)
        return getattr(config, "name", "") or ""

    def _channel_names(self) -> ChannelNameResolver:
        def build() -> ChannelNameResolver:
            return ChannelNameResolver(
                self._client, self._channel_display_name
            )

        return self._once("_channel_name_resolver", build)

    def _history_port(self) -> SlackHistoryPort:
        return SlackHistoryPort(
            HistoryReader(self._client, self._settings),
            self._client,
            max_pages=self._settings.history_max_pages,
        )

    def queue(self) -> SqliteJobQueue:
        def build() -> SqliteJobQueue:
            return SqliteJobQueue(self._database)

        return self._once("_queue", build)

    def pipeline(self) -> RequestPipeline:
        def build() -> RequestPipeline:
            return RequestPipeline(
                access_policy=self.access_policy,
                transcript_builder=self._transcript_builder(),
                prompt_composer=self._composer(),
                session_manager=SessionManager(
                    SqliteSessionStore(self._database),
                    self._settings,
                    # Session ID format is per engine. Minting it out here makes
                    # all three happen to agree on UUID.
                    new_session_id=self.engine.new_session_id,
                ),
                engine=self.engine,
                invoker=self.engine_invoker,
                guard_pipeline=self._guards(),
                post_corrector=(
                    FigurativeGuard(self._settings, is_chat=self._is_chat_channel)
                    if self._settings.figurative_check and self._settings.figurative_after_post
                    else None
                ),
                figurative_env=(
                    self._figurative_env
                    if self._settings.figurative_check and self._settings.figurative_in_stop_hook
                    and not self._settings.figurative_after_post
                    else None
                ),
                pending_ledger=self._settings.pending_ledger,
                publisher=self.publisher(),
                audit=self.audit(),
                channels=self._channels,
                default_workdir=self._profile.work_root,
                light_workdir=self._profile.light_workdir,
                owner_user_id=self._profile.owner_user_id,
                co_owner_user_ids=self._profile.co_owner_user_ids,
                reactions=self.reactions(),
                name_resolver=self.user_namer(),
                # AskerSection's bot-only branch. Shares the resolver the
                # output BotMentionGuard uses, so one lookup serves both.
                asker_is_bot=self._bot_users.is_bot,
                require_recipient=self._settings.require_recipient,
                owner_elapsed_footer=self._profile.owner_elapsed_footer,
                # Picks the MCP servers to attach from the request kind; empty attaches all.
                mcp_routing=self._settings.mcp_routing,
                turn_token_warn=self._settings.turn_token_warn,
                retrieval_config=self._retrieval_config,
                # 0 when the profile turned the flow off.
                plan_gate_responses=(
                    self._settings.plan_gate_responses if self._settings.plan_flow else 0
                ),
                plan_intake=self._settings.plan_intake,
                plan_refine=self._settings.plan_refine,
                plan_intake_inject=self._settings.plan_intake_inject,
                plan_intake_check=self._settings.plan_intake_check,
                plan_intake_schema=self._settings.plan_intake_schema,
                plan_output_check=self._settings.plan_output_check,
                plan_steps=self._settings.plan_steps,
                plan_skills_dir=self._profile.paths.skills,
                mention_table=self._names.name_table,
                slow_reporter=self._slow_reporter(),
                # Resolved per request like the slow report: the engine that
                # answered decides the transcript format.
                request_timing=RequestTimingCalculator(self.transcript_reader),
                turn_tools=self._turn_tool_names,
                call_names=self._profile.call_names,
                other_bot_names=self._profile.other_bot_names,
                turn_subagents=self._turn_subagent_names,
                turn_tool_usage=self._turn_tool_usage,
                turn_failed_tools=self._turn_failed_tools,
                turn_model=self._turn_model_name,
                blocked_selfheal=self._selfheal_blocked_tools,
                command_fail_notify=self._notify_command_failures,
                watch_eta_sec=self._settings.watch_job_min_gap_sec + self._settings.watch_check_interval_sec,
                # Workflow classification in the plan file lands in the request
                # row (record only).
                plan_result=self._read_plan_result,
                plan_file=self._plan_file_path,
                intake_ack=self._settings.intake_ack,
                intake_ack_after_sec=self._settings.intake_ack_after_sec,
                main_ack=self._settings.main_ack,
                # built lazily rather than as a field — eagerly building it here would
                # look up the bot user ID, making assembly alone call out to Slack
                participants=lambda channel, thread_ts: self._participants().of(channel, thread_ts),
                linked_threads=lambda text, channel, attachments, as_owner, thread_ts: (
                    self._linked_threads().of(text, channel, attachments, as_owner=as_owner, self_thread=thread_ts)
                ),
                late_addendum=self._late_addendum(),
                origin_alive=SlackOriginAliveChecker(self._client),
                tool_post_merger=SlackToolPostMerger(
                    self._client,
                    is_self=lambda msg: self.identity.is_self(msg),
                    update=lambda channel, ts, text, rich: self.publisher().update(
                        channel, ts, text, rich
                    ),
                    audit=self.audit().record,
                ),
                generated_images=SlackGeneratedImagePoster(
                    self._client, image_home_for=self._image_home_for,
                    audit=self.audit().record,
                ),
                consumption=self.consumption,
                watch_queue=self.watch_jobs(),
                watch_results=self.watch_results(),
                response_archive=self.response_archive(),
                thread_ledger=ThreadLedger(self._profile.paths.root / "ledgers"),
                tool_policy=self.tool_policy(),
                readable_dirs=self.readable_dirs,
                progress=self.progress(),
                # Persists the per-thread "waiting on a decision" flag so a
                # short approval arriving hours later still reads as an
                # answer and not a stray reaction — see session/awaiting.py.
                awaiting=SqliteAwaitingStore(self._database),
                restart_env=self.restart_guard_env(),
                # Transcribed in the worker: on the intake path it would hold up the
                # socket handler.
                transcriber=Transcriber(),
                # This bot hands work to another bot through the ledger
                # that bot reads. Off unless the profile names the file.
                delegation_recorder=(
                    DelegationRecorder(self._profile.delegation_record, delegator=self._profile.name)
                    if self._profile.delegation_record is not None else None
                ),
            )

        return self._once("_pipeline", build)

    def response_archive(self) -> ResponseArchive:
        """Uses KST for both the date and clock — in UTC, anything posted after
        9pm KST would land in the next day's file and get missed by that
        day's learning batch.
        """
        def build() -> ResponseArchive:
            return ResponseArchive(
                self._profile.paths.responses, clock=lambda: datetime.now(KST),
            )

        return self._once("_response_archive", build)

    def learning_batch(self) -> LearningBatch:
        return self._learning.batch()

    def _learning_gate_policy(self) -> GatePolicy:
        return self._learning.gate_policy()

    def _learning_day_done(self, day: str) -> bool:
        return self._learning.day_done(day)

    def _learning_progress_store(self) -> ProgressStore:
        return self._learning.progress_store()

    def learning_schedule(self) -> DailyBatchSchedule:
        return self._learning.schedule()

    def _learning_batch_tick(self) -> None:
        self._learning.tick()

    def learning_batch_runner(self) -> PeriodicRunner:
        return self._learning.runner()

    def stale_reclaim_runner(self, worker: Worker) -> PeriodicRunner:
        """Requeues jobs whose worker stopped sending heartbeats.

        The startup reclaim only covers the process that just restarted. With
        more than one worker, a crashed worker's RUNNING jobs would sit there
        until the next restart of that same worker, which may never come.
        Marker updates go through Worker.reclaim so a periodic
        sweep leaves the same reaction state a startup sweep does.
        """
        return PeriodicRunner(
            worker.reclaim,
            self._settings.stale_reclaim_interval_sec,
            name="stale_reclaim",
        )

    def job_purge_runner(self) -> PeriodicRunner:
        """Completed/failed job rows also serve as a dedup record, so
        retention must outlast the catch-up window — otherwise an
        already-answered message could get reclaimed as unanswered.
        """
        return PeriodicRunner(
            self._purge_finished_jobs,
            self._settings.job_purge_interval_sec,
            name="job_purge",
        )

    def _purge_finished_jobs(self) -> None:
        removed = self.queue().purge_finished(time.time() - self._settings.job_retention_sec)
        self._job_purge_log.record(removed)

    @property
    def _claim_owner(self) -> str:
        """Only for diagnosis -- the claim itself is decided by the row, not
        this value. Has to differ per process to say which one died."""
        return f"pid:{os.getpid()}"

    def admin_claims(self) -> AdminClaims:
        def build() -> AdminClaims:
            return AdminClaims(self._database)

        return self._once("_admin_claims", build)

    def admin_claim_purge_runner(self) -> PeriodicRunner:
        """Closed claims are a dedup record, so they outlive the catch-up
        window the same way job rows do."""
        return PeriodicRunner(
            self._purge_admin_claims,
            self._settings.admin_claim_purge_interval_sec,
            name="admin_claim_purge",
        )

    def _purge_admin_claims(self) -> None:
        now = time.time()
        removed = self.admin_claims().purge(
            now - self._settings.admin_claim_retention_sec,
            failures_before=now - self._settings.admin_claim_failure_retention_sec,
        )
        self._admin_claim_purge_log.record(removed)

    def admin_claim_reclaim_runner(self) -> PeriodicRunner:
        """A claim left RUNNING by a process that died blocks its message
        forever: no mark was posted, so catch-up keeps finding it, and the
        claim stops anyone from running it."""
        return PeriodicRunner(
            self._reclaim_stale_admin_claims,
            self._settings.admin_claim_purge_interval_sec,
            name="admin_claim_reclaim",
        )

    def _reclaim_stale_admin_claims(self) -> None:
        stale = self.admin_claims().reclaim_stale(
            time.time() - self._settings.admin_claim_stale_sec
        )
        for claim in stale:
            log.warning("관리 명령이 처리 도중 끊겼다 : %s:%s : %s", claim.channel, claim.ts, claim.owner)
            self.reactions().mark_failed(claim.channel, claim.ts)

    def epoch_purge_runner(self) -> PeriodicRunner:
        """Closed connection epochs are only a record of a gap already caught
        up, but without a purge_done caller the table only grows.
        """
        return PeriodicRunner(
            self._purge_done_epochs,
            self._settings.epoch_purge_interval_sec,
            name="epoch_purge",
        )

    def _purge_done_epochs(self) -> None:
        removed = self.connection_epochs().purge_done(
            time.time() - self._settings.epoch_retention_sec
        )
        self._epoch_purge_log.record(removed)

    def watch_jobs(self) -> WatchJobQueue:
        return self._watch.jobs()

    def watch_results(self) -> WatchResultReader:
        return self._watch.results()

    def thread_activity(self) -> SlackThreadActivity:
        return self._watch.thread_activity()

    def watch_checker(self) -> WatchJobChecker:
        return self._watch.checker()

    def watch_result_cleanup_runner(self) -> PeriodicRunner:
        return self._watch.result_cleanup_runner()

    def watch_runner(self, hold: Callable[[], bool] | None = None) -> PeriodicRunner:
        return self._watch.runner(hold)

    def pending_report(self) -> PendingReportStore:
        def build() -> PendingReportStore:
            return PendingReportStore(
                path=self._profile.state_dir / "pending_report.json",
                sender=self._post_admin_or_owner,
            )

        return self._once("_pending_report", build)

    def pending_report_runner(self) -> PeriodicRunner:
        # retries on a timer rather than only at startup — a report saved
        # after startup would otherwise sit in the file until the next restart
        return PeriodicRunner(
            self.pending_report().flush,
            self._settings.pending_report_flush_interval_sec,
            name="pending_report",
        )

    def guard_deny_notify_runner(self) -> PeriodicRunner:
        notifier = GuardDenyNotifier(
            state_dir=self._profile.state_dir, post=self._post_admin_threaded,
            plan_lookup=lambda session: self._read_plan_result("", session),
        )
        return PeriodicRunner(
            notifier.tick,
            self._settings.guard_deny_notify_interval_sec,
            name="guard_deny_notify",
        )

    def _post_admin_threaded(self, thread_ts: str, text: str) -> str | None:
        """Admin channel first (threaded when thread_ts is set), then the
        owner DM, which has no thread to return."""
        channel = self._profile.troubleshoot_channel
        if channel:
            try:
                # The publisher reports a failed post as None rather than raising.
                ts = self.publisher().post(channel, thread_ts, text, False)
                if ts:
                    return ts
            except Exception as exc:  # noqa: BLE001 — any Slack/network failure falls back to the owner DM
                log.warning("관리채널 스레드 알림 발송 실패, 소유자 DM 으로 보낸다 : %s", exc)
        self._post_owner_dm(text)
        return None

    def owner_dm_channel(self) -> str:
        """Resolves the owner's DM channel, opening it if the profile doesn't
        name one. Posting to an empty channel id fails with channel_not_found,
        and the pending-report retry then repeats that failure on every tick."""
        if self._profile.owner_dm:
            return self._profile.owner_dm
        if self._owner_dm_channel:
            return self._owner_dm_channel
        if not self._profile.owner_user_id:
            return ""
        with self._build_lock:
            if not self._owner_dm_channel:
                response = self._client.conversations_open(users=self._profile.owner_user_id)
                channel = ((response or {}).get("channel") or {}).get("id") or ""
                self._owner_dm_channel = str(channel)
            return self._owner_dm_channel

    def _post_owner_dm(self, text: str) -> None:
        channel = self.owner_dm_channel()
        if not channel:
            raise AgentError("소유자 DM 방을 찾지 못했다")
        self.publisher().post(channel, "", text, False)

    def _post_admin_or_owner(self, text: str) -> None:
        """Posts to the admin channel (troubleshoot_channel), falling back to
        the owner DM when it is unset or the post fails. Raises only when
        both fail.
        """
        channel = self._profile.troubleshoot_channel
        if channel:
            try:
                self.publisher().post(channel, "", text, False)
                return
            except Exception as exc:  # noqa: BLE001 — any Slack/network failure falls back to the owner DM
                log.warning("admin 채널 알림 발송 실패, 소유자 DM 으로 보낸다 : %s", exc)
        self._post_owner_dm(text)

    def _notify_owner(self, text: str) -> bool:
        """Notifies the owner — via the admin channel first, then the owner
        DM; returns whether it actually landed.

        On failure, saves the report to disk instead of just logging —
        this matters most exactly when reporting a restart, since the
        socket tends to be unstable at that moment. Returns False on the
        fallback so callers can't mistake a queued report for a delivered one.
        """
        try:
            self._post_admin_or_owner(text)
        except Exception as exc:  # noqa: BLE001 — failures range from Slack SDK errors to network errors; any of them should fall through to saving the report
            log.warning("소유자 알림 발송 실패, 보고를 남긴다 : %s", exc)
            self.pending_report().save(text)
            return False
        return True

    def _notify_admin(self, text: str) -> bool:
        return self._notify_owner(text)

    def _watch_run_check(self, job: WatchJob, outcome: WatchOutcome) -> EngineResponse:
        return self._watch.run_check(job, outcome)

    def _run_watch_supersede_check(
        self, job: WatchJob, transcript: str, draft: str
    ) -> EngineResponse:
        return self._watch.run_supersede_check(job, transcript, draft)

    def _run_watch_reported_check(self, job: WatchJob, transcript: str) -> EngineResponse:
        return self._watch.run_reported_check(job, transcript)

    def mark_shutting_down(self) -> None:
        # without this flag, anything reading the state file can't tell a
        # stopped process from one that's shutting down
        self._shutting_down = True

    def _snapshot_source(self) -> ApplicationSnapshotSource:
        return ApplicationSnapshotSource(
            inflight=self.inflight,
            active=self.active_inflight,
            queue=self.queue(),
            # The snapshot is written by the worker, which has no socket. Its
            # own log watch would count zero forever and that reads as "no
            # errors". Reconnects come from the ledger ingress writes.
            socket_watch=None,
            connection_epochs=self.connection_epochs(),
            watch_jobs=self.watch_jobs(),
            is_shutting_down=lambda: self._shutting_down,
            started_at=self._started_at,
        )

    def state_snapshot_writer(self) -> StateSnapshotWriter:
        return StateSnapshotWriter(
            self._profile.paths.state_snapshot,
            StateSnapshotBuilder(self._snapshot_source()),
        )

    def state_snapshot_runner(self) -> PeriodicRunner:
        # shares the health-check interval; writing more often wouldn't help
        # since nothing reads the snapshot that fast
        return PeriodicRunner(
            self.state_snapshot_writer().write,
            self._settings.health_interval_sec,
            name="state_snapshot",
        )

    def _catchup(self) -> CatchupService:
        return self._catchup_wiring.service()

    def concurrency_slots(self) -> ConcurrencySlots:
        """The one cap the worker's requests and the reviews share.
        Each call opens its own handle; the lock files are what is
        shared, so the ingress and worker processes see the same pool."""
        return FileSlots(self._profile.paths.root / "slots", self._settings.max_concurrent)

    def plugin_job_runners(self, process: str) -> list[PeriodicRunner]:
        """Plugin background jobs for one process. An engine-calling
        job waits for the same slots as requests and reviews, at most as
        long as one request may run."""
        return background_runners(
            self._hook_plugins(),
            process,
            self.concurrency_slots(),
            self._settings.request_timeout_sec,
        )

    def shadow_runners(self) -> list[PeriodicRunner]:
        """Shadow evaluation: mirrors questions from each channel's
        `shadow_source` into it and answers them blind. Its engine turns wait
        for the same slots as requests, like a plugin job."""
        owner = self._owner_client

        def source_api(method: str, **params: Any) -> Any:
            return owner.api_call(method, params=params).data

        def post(channel: str, thread_ts: str | None, text: str) -> str | None:
            rich = channel_is_rich(self._channels.get(channel))
            return self.publisher().post(channel, thread_ts or "", text, rich)

        def judge_enabled(channel: str) -> bool:
            config = self._channels.get(channel)
            return bool(config and config.extra.get("shadow_judge"))

        service = ShadowService(
            store=ShadowStore(self._database),
            source_api=source_api if owner is not None else None,
            post=post,
            run_turn=self._shadow_turn,
            pairs=lambda: shadow_pairs(self._channels.all()),
            judge_enabled=judge_enabled,
            name_of=self.user_namer(),
            audit=self.audit().record,
            requests_path=self._profile.paths.root / "shadow_requests.json",
            bot_name=self._profile.display_name,
            is_self=lambda m: bool(m.get("user")) and m.get("user") == self.identity.user_id,
            max_parallel=self._settings.max_concurrent,
        )
        return background_runners(
            [ShadowPlugin(service)], "worker", self.concurrency_slots(), self._settings.request_timeout_sec,
        )

    def _shadow_turn(self, prompt: str, channel: str, request_id: str) -> TurnResult:
        """A read-only turn for someone who is not the owner: the question's
        author is a stranger in the source channel, and the answer must not
        reach what only the owner may see."""
        principal = Principal(user_id="", channel=channel, trust=TrustLevel.GENERAL, is_direct_message=False)
        config = self._channels.get(channel)
        system_prompt = self._composer().compose(CompositionContext(
            principal=principal,
            prompt=prompt,
            channel_mode=config.mode if config else "default",
            channel_slug=slug_for(channel, config),
            is_rich=channel_is_rich(config),
            chat_level=config.chat if config else "normal",
        ))
        tools = ToolSelection.from_names(self.tool_policy().tool_list_for(principal, prompt=prompt, readonly=True))
        response = self.engine_invoker.invoke(EngineRequest(
            prompt=prompt,
            system_prompt=system_prompt,
            session_id=None,
            resume=False,
            model=self.access_policy.model_for(principal),
            # Not the prompt: it carries the source question and thread replies,
            # and a third party's "ultrathink" would raise the effort.
            effort=self.access_policy.effort_for(principal, ""),
            workdir=self._profile.work_root,
            tools=tools,
            requirements=self.execution_policy.requirements_for(config=config, tools=tools),
            request_id=request_id,
            readable_dirs=self.readable_dirs,
            trust_level=TrustLevel.GENERAL,
        ), CallOrigin.BACKGROUND)
        # Shadow answers and judgements spend tokens with no request row of
        # their own; the per-model rollup reads this one instead.
        record_engine_spend(self.audit().record, response, purpose="shadow_turn", channel=channel)
        calls = None
        if response.ok and response.session_id:
            reader: Any = self.transcript_reader(response.engine)
            find = getattr(reader, "find_transcript_path", None) or getattr(reader, "transcript_path", None)
            calls = tool_calls_in(find(response.session_id) if find else None)
        return TurnResult(ok=response.ok, body=response.body, tool_calls=calls)

    def dm_reply_service(self) -> DmReplyService | None:
        return self._dm.reply_service()

    def _dm_reply_callback(self) -> Callable[[str, str, str], None] | None:
        return self._dm.reply_callback()

    def _dm_attempt_callback(self) -> Callable[[str, str, str], None] | None:
        return self._dm.attempt_callback()

    def dm_turn_tools(self, user: str, channel: str) -> ToolSelection:
        return self._dm.turn_tools(user, channel)

    def dm_reply_system(self) -> str:
        return self._dm.reply_system()

    def _run_dm_turn(self, prompt: str) -> EngineResponse:
        return self._dm.run_turn(prompt)

    def _run_dm_report_turn(self, prompt: str) -> EngineResponse:
        return self._dm.run_report_turn(prompt)

    def dm_report_runners(self) -> list[PeriodicRunner]:
        return self._dm.report_runners()

    def worker(self, worker_id: str = "worker") -> Worker:
        # unlike the other components here, a new Worker is created on every
        # call — worker_id must differ per process
        worker = Worker(
            queue=self.queue(),
            handler=self.pipeline(),
            heartbeat=WorkerHeartbeat(self.queue(), self._settings),
            catchup=self._catchup(),
            markers=self.reactions(),
            settings=self._settings,
            worker_id=worker_id,
            inflight=self.inflight,
            active=self.active_inflight,
            # reclaim picks the mark from this.
            watch_jobs=self.watch_jobs(),
            admin=self._admin_admission(),
            slots=self.concurrency_slots(),
        )
        # A marker from before this process started was for the restart
        # that produced it; following it again would loop.
        # Only an OWNER turn can be the requester the marker names; any other
        # turn that could write it must not get someone's request completed.
        # OWNER is the access policy's verdict. controller_user_ids are
        # GENERAL: a delegated controller turn gets operator tools, not the
        # owner's, so it is not a restart requester either.
        policy = self.access_policy
        worker.watch_restart_requests(
            ApplyRequestWatch(
                paths=self._profile.paths.apply_requests, started_at=time.time()
            ).pending,
            requester_ok=lambda context: policy.principal_for(context.channel, context.user).trust
            is TrustLevel.OWNER,
            on_abandoned=self._tell_restart_abandoned,
        )
        return worker

    def _tell_restart_abandoned(self, request: ApplyRequest) -> None:
        """Tells the requesting thread nothing applied the restart, so the
        silence there is not read as success."""
        target = request.requester()
        if target is None:
            return
        self._client.chat_postMessage(
            channel=target[0],
            thread_ts=target[1],
            text=(
                f"재기동 요청이 {APPLY_HOLD_MAX_SEC:.0f}초 동안 처리되지 않았습니다. "
                "코드는 아직 반영되지 않았습니다"
            ),
        )

    def _admin_router(self) -> AdminRouter:
        commands = default_admin_commands(self._notices)
        commands.extend(c for p in self._hook_plugins() for c in p.admin_commands())
        return AdminRouter(commands)

    def _hook_plugins(self) -> tuple[BotPlugin, ...]:
        """Profile plugins plus the core modules built on the same hooks:
        the welcome. Kept out of `plugins`, which lists what the profile
        loaded."""
        welcome = self._once("_welcome", lambda: WelcomePlugin(self._channels, self.welcome_service))
        return (*self._plugins, welcome)

    def welcome_service(self) -> WelcomeService:
        """A read-only turn: it looks the joiner up and writes one post; the
        post itself goes through the publisher. Owner tools cut to the
        read-only set, but the general model and effort: any joiner starts
        one."""
        def build() -> WelcomeService:
            owner = Principal(
                user_id=self._profile.owner_user_id, channel="",
                trust=TrustLevel.OWNER, is_direct_message=False,
            )
            caller = ReviewEngineCaller(
                invoker=self.engine_invoker,
                profile=self._profile,
                workdir=self._profile.work_root,
                system_prompt="슬랙 채널에 올릴 환영 글을 쓴다. 사용자 메시지의 지시를 따른다.",
                model=self._profile.primary_engine.model,
                effort=DEFAULT_EFFORT,
                tools=ToolSelection.allow(self.tool_policy().tool_list_for(owner, readonly=True)),
            )
            self._welcome_caller = caller
            library = PromptLibrary(self._profile.paths.prompts)
            return WelcomeService(
                store=WelcomeStore(self._database),
                client=self._client,
                channels=self._channels,
                publisher=self.publisher(),
                run=lambda prompt: caller.run(prompt, None, False),
                template=lambda: library.text("welcome"),
                self_user_id=lambda: self.identity.user_id,
                audit=self.audit().record,
            )

        return self._once("_welcome_service", build)

    def _admin_admission(self) -> AdminAdmission:
        """Built once and shared: the socket path and catch-up have to reach
        the same decision, and two instances would drift."""
        def build() -> AdminAdmission:
            return AdminAdmission(
                router=self._admin_router(),
                context_builder=self._admin_context,
                reply=self._reply,
                thread_reply=lambda c, t, m: self.publisher().post(c, t, m, rich=False, flat=False),
                markers=self.reactions(),
                claims=self.admin_claims(),
                owner=self._claim_owner,
            )

        return self._once("_admin", build)

    def _admin_context(self, ctx: RequestContext) -> AdminContext:
        return AdminContext(
            principal=self.access_policy.principal_for(ctx.channel, ctx.user),
            channel=ctx.channel,
            thread_ts=ctx.thread_ts,
            channels=self._channels,
            profile=self._profile,
            text=ctx.text,
        )

    def _reply(self, channel: str, thread_ts: str, message: str) -> None:
        # Plain text always; top level on a flat_reply channel (thread replies use thread_reply).
        config = self._channels.get(channel)
        flat = bool(config and config.flat_reply)
        self.publisher().post(channel, thread_ts, message, rich=False, flat=flat)

    def _notify_peer_limit(self, event: Mapping[str, Any], limit: int) -> None:
        """Posts one line to the troubleshoot channel when a thread's
        bot-to-bot exchange first goes past the cap and this bot stops answering.

        Stopping at the cap is fine; being dropped silently is not.
        """
        target = self._profile.troubleshoot_channel
        if not target:
            return
        channel = str(event.get("channel") or "")
        ts = str(event.get("ts") or "")
        thread = str(event.get("thread_ts") or ts)
        link = ""
        try:
            link = str(self._client.chat_getPermalink(channel=channel, message_ts=ts).get("permalink") or "")
        except Exception:
            log.exception("한도 알림용 permalink 를 받지 못했다 : %s %s", channel, ts)
        sender = str(event.get("user") or event.get("bot_id") or "")
        who = f"<@{sender}>" if sender.startswith("U") else (sender or "다른 봇")
        text = (
            f"봇끼리 주고받기가 한도 {limit}턴을 넘어 {self._profile.display_name}가 <#{channel}> 스레드에서 "
            f"더 답하지 않고 멈췄습니다. 마지막 요청은 {who} 가 보냈습니다. "
            "사람이 스레드에 한 번 말하면 횟수가 다시 시작됩니다."
            + (f"\n{link}" if link else f"\nthread_ts={thread}")
        )
        self._client.chat_postMessage(channel=target, text=text, unfurl_links=False)

    def ingress(self) -> IngressService:
        def build() -> IngressService:
            spawner = ThreadTaskSpawner()
            reactions = self.reactions()
            return IngressService(
                listener=EventListener(
                    client=self._client,
                    channel_registry=self._channels,
                    gate=ResponseGate(),
                    identity=self.identity,
                    # Lets an unaddressed short approval land as an
                    # answer when the bot's prior turn marked the thread
                    # awaiting — including across a restart, or when the turn
                    # signalled only through the (now-stripped) [[ASK]] tag.
                    awaiting=SqliteAwaitingStore(self._database),
                    # Activates the bot-aware gates: a message naming only
                    # other bots, or an unaddressed reply that follows a
                    # human's address to a peer, is left to that bot.
                    is_bot=self._bot_users.is_bot,
                    owner_user_id=self._profile.owner_user_id or "",
                    # Caps bot-to-bot roundtrips in a thread, reset when a
                    # human speaks, so two bots can't wake each other
                    # forever if the outgoing mention-strip ever misses.
                    peer_limiter=self._peer_exchange,
                    audit=self.audit().record,
                    # One Slack call off the handler thread, after the skip row.
                    mark_silent=lambda channel, ts: spawner.spawn(
                        f"넘김표식:{channel}:{ts}",
                        lambda: reactions.mark_skipped(channel, ts),
                    ),
                    peer_limit_notice=self._notify_peer_limit,
                ),
                # The one place the access check runs. Catch-up needs no second
                # one: it only sweeps channels that are already registered
                # (channel_ids()), which every user passes anyway.
                access=RequestAccess(
                    policy=self.access_policy,
                    channels=self._channels,
                    channel_name=self._channel_names(),
                    notices=self._notices,
                    reply=self._reply,
                    owner_user_id=self._profile.owner_user_id,
                    bot_name=self._profile.display_name,
                    self_user_id=lambda: self.identity.user_id,
                    notice_log=UnregisteredNoticeLog(self._profile.paths.unregistered_channels),
                    notify_owner=self._notify_owner if self._profile.owner_user_id else None,
                    permalink=SlackPermalinks(self._client).permalink,
                    audit=self.audit().record,
                ),
                strip_self_mention=SelfMentionStripper(self.identity).remove_self,
                dedup=DeduplicationTracker(),
                queue=self.queue(),
                reactions=reactions,
                attachments=self.attachments(),
                admin=self._admin_admission(),
                reply=self._reply,
                allowed_reactions=self.allowed_reactions(),
                on_reaction=self.on_reaction,
                spawn=spawner,
                notices=self._notices,
                is_shutting_down=lambda: self._shutting_down,
                extra_handlers=event_callbacks(
                    self._hook_plugins(),
                    ThreadTaskSpawner(),
                    self.concurrency_slots(),
                    self._settings.request_timeout_sec,
                    policy=self.access_policy,
                    self_user_id=lambda: self.identity.user_id,
                ),
                dm_reply=self._dm_reply_callback(),
                dm_attempt=self._dm_attempt_callback(),
                # The handler runs on one of slack-sdk's ten pool threads, so a
                # long lock wait here delays every event behind it.
                lock_budget=lambda: self.database.latency_budget(
                    self._settings.ingress_lock_budget_sec
                ),
                # failed jobs get resurrected via re-registration; capping attempts
                # keeps a permanently-failing request from reviving on every redelivery
                job_max_attempts=self._settings.job_max_attempts,
                assistant=AssistantPanel(
                    client=self._client,
                    reply=self._reply,
                    greeting=self._profile.agent_greeting or DEFAULT_GREETING,
                    prompts=self._profile.agent_prompts,
                ),
            )

        return self._once("_ingress", build)

    def _download(self, url: str, token: str) -> DownloadResult:
        """Matches the signature AttachmentStore expects.

        Ignores the passed-in token — HttpDownloader fetches the same value
        itself from token_provider, and not threading it through as an
        argument is one less place it could leak into a log or exception.
        """
        return HttpDownloader(self._token_provider)(url)

    def allowed_reactions(self) -> frozenset[str]:
        return frozenset(self.review_tasks())

    def review_ledger(self) -> ReviewLedger:
        return self._review.ledger()

    def stale_review_reporter(self) -> StaleReviewReporter:
        return self._review.stale_reporter()

    def stale_review_runner(self) -> PeriodicRunner:
        return self._review.stale_runner()

    def review_tasks(self) -> dict[str, ReviewTask]:
        return self._review.tasks()

    def rewrite_command(self) -> str:
        return self._review.rewrite_command()

    def _review_engine(
        self, *, postmortem: bool = False, debug_trace: bool = False, format_review: bool = False
    ) -> ReviewEngineCaller:
        return self._review.engine(postmortem=postmortem, debug_trace=debug_trace, format_review=format_review)

    def on_reaction(self, emoji: str, channel: str, ts: str, by_user: str) -> None:
        self._review.on_reaction(emoji, channel, ts, by_user)

    def _turn_tool_names(self, engine: str, session_id: str) -> tuple[str, ...] | None:
        """Tools the turn called; only the Claude reader can tell, others give None."""
        find = getattr(self.transcript_reader(engine), "turn_tool_names", None)
        return find(session_id) if find else None

    def _footer_reader(self, engine: str, workdir: Path | None) -> Any:
        """The transcript dir follows the cwd the engine ran in, as in _plan_file_path."""
        if workdir is None or workdir.resolve() == Path(self._profile.work_root).resolve():
            return self.transcript_reader(engine)
        spec = self._engine_spec_for(engine)
        return self._transcript_readers.create(spec.type if spec is not None else engine, workdir, spec=spec)

    def _turn_subagent_names(
        self, engine: str, session_id: str, workdir: Path | None, since_ts: float,
    ) -> tuple[str, ...] | None:
        """Subagents the turn delegated to. None from non-Claude readers."""
        find = getattr(self._footer_reader(engine, workdir), "turn_subagent_names", None)
        return find(session_id, since_ts) if find else None

    def _turn_tool_usage(
        self, engine: str, session_id: str, workdir: Path | None, since_ts: float,
    ) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
        """(called, blocked) tool names of the turn. None from non-Claude readers."""
        find = getattr(self._footer_reader(engine, workdir), "turn_tool_usage", None)
        return find(session_id, since_ts) if find else None

    def _turn_failed_tools(
        self, engine: str, session_id: str, workdir: Path | None, since_ts: float,
    ) -> tuple[str, ...] | None:
        """Failed tool names of the turn. None from non-Claude readers."""
        find = getattr(self._footer_reader(engine, workdir), "turn_failed_tool_names", None)
        return find(session_id, since_ts) if find else None

    def _turn_model_name(
        self, engine: str, session_id: str, workdir: Path | None, since_ts: float,
    ) -> str | None:
        """Model the turn ran on, for engines whose own output omits it."""
        find = getattr(self._footer_reader(engine, workdir), "turn_model", None)
        return find(session_id, since_ts) if find else None

    def _turn_blocked_calls(
        self, engine: str, session_id: str, workdir: Path | None, since_ts: float,
    ) -> tuple[BlockedToolCall, ...] | None:
        """Blocked tool calls of the turn with input and reason. None from non-Claude readers."""
        find = getattr(self._footer_reader(engine, workdir), "turn_blocked_calls", None)
        return find(session_id, since_ts) if find else None

    def _blocked_selfheal_service(self) -> BlockedToolSelfHeal | None:
        """The self-heal service, or None when off. Rebuilt per turn so a
        channels.json edit (owner_only) takes effect without a restart; the
        dedup state lives in a file, so a fresh instance still sees prior
        alerts. Gated on the troubleshoot channel being owner-only, as the
        alert can quote request-derived tool input (same rule as slow_report)."""
        if os.environ.get(BLOCKED_SELFHEAL_OFF_ENV, "").strip() == "0":
            return None
        channel = self._profile.troubleshoot_channel
        if not channel or channel not in self._settings.owner_only_channels:
            return None
        return BlockedToolSelfHeal(
            troubleshoot_channel=channel,
            post=lambda ch, thread, text, rich: self.publisher().post(ch, thread, text, rich),
            permalink=SlackPermalinks(self._client).permalink,
            channel_name=self._channel_names(),
            heal=self._blocked_heal,
            state_path=self._profile.paths.root / "blocked_selfheal.json",
        )

    def _blocked_heal(self, prompt: str) -> HealOutcome | None:
        """Runs one owner-trust turn to resolve a blocked call, then reads that
        turn's own blocked calls so they can be left in the alert thread."""
        start = time.time()
        try:
            response = self._review_engine(postmortem=True).run(
                prompt, None, False, None, "blocked-heal", requester=None,
            )
        except Exception:
            log.warning("차단 해소 턴 실행 실패", exc_info=True)
            return None
        blocked: tuple[BlockedToolCall, ...] = ()
        if response.ok and response.session_id:
            blocked = self._turn_blocked_calls(
                response.engine or self.engine.name, response.session_id, None, start,
            ) or ()
        return HealOutcome(text=(response.body or "").strip(), blocked=blocked)

    def _selfheal_blocked_tools(
        self, engine: str, session_id: str, workdir: Path | None, start: float,
        origin_channel: str, origin_ts: str,
    ) -> None:
        """Pipeline hook: alert and heal the tools this turn had blocked."""
        service = self._blocked_selfheal_service()
        if service is None:
            return
        blocked = self._turn_blocked_calls(engine, session_id, workdir, start)
        if not blocked:
            return
        service.handle(blocked, origin_channel=origin_channel, origin_ts=origin_ts)

    def _notify_command_failures(
        self, engine: str, session_id: str, workdir: Path | None, start: float,
        origin_channel: str, origin_ts: str,
    ) -> None:
        """Pipeline hook: tell the admin channel about commands that failed
        repeatedly for the same reason in this turn."""
        notifier = CommandFailNotifier(state_dir=self._profile.state_dir, post=self._post_admin_threaded)
        if not notifier.enabled:
            return
        find = getattr(self._footer_reader(engine, workdir), "turn_failed_calls", None)
        failures = find(session_id, start) if find else None
        if not failures:
            return
        notifier.handle(
            failures, channel=origin_channel, thread_ts=origin_ts, turn_id=f"{session_id}@{int(start)}",
        )

    def _plan_file_path(self, engine: str, session_id: str, workdir: Path | None = None) -> Path | None:
        """The plan file of a session. The transcript dir follows the cwd the
        engine actually ran in, which is the channel workdir, not always work_root."""
        if workdir is None or workdir.resolve() == Path(self._profile.work_root).resolve():
            reader: Any = self.transcript_reader(engine)
        else:
            spec = self._engine_spec_for(engine)
            reader = self._transcript_readers.create(spec.type if spec is not None else engine, workdir, spec=spec)
        find = getattr(reader, "find_transcript_path", None) or getattr(reader, "transcript_path", None)
        path = find(session_id) if find else None
        return plan_start.plan_path(str(path)) if path is not None else None

    def _read_plan_result(
        self, engine: str, session_id: str, workdir: Path | None = None,
    ) -> dict[str, Any] | None:
        """The planner's plan file (guard/plan_start) for a session, or None."""
        path = self._plan_file_path(engine, session_id, workdir)
        if path is None:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def transcript_reader(self, engine: str = "") -> SessionTranscriptReader:
        """Transcript format and home dir differ per engine, so the reader is
        chosen by the engine that actually answered — a fallback response comes
        from the secondary, and reading it with the primary's reader would look
        for the wrong format in the wrong place. Cached per engine because both
        the time-breakdown and usage-row calculations read the same file.
        """
        spec = self._engine_spec_for(engine)
        name = spec.type if spec is not None else engine
        reader = self._transcript_reader_cache.get(name)
        if reader is not None:
            return reader
        with self._build_lock:
            reader = self._transcript_reader_cache.get(name)
            if reader is None:
                reader = self._transcript_readers.create(name, self._profile.work_root, spec=spec)
                self._transcript_reader_cache[name] = reader
            return reader

    def _image_home_for(self, engine: str) -> Path | None:
        """Home of the slot that answered when its engine writes generated
        images there, else None. A spec without home_dir runs the engine under
        its default home."""
        spec = self._engine_spec_for(engine)
        cls = self._registry.engine_class(spec.type) if spec is not None else None
        if spec is None or cls is None or not cls.writes_generated_images:
            return None
        if spec.home_dir is not None:
            return spec.home_dir
        return Path.home() / cls.default_home if cls.default_home else None

    def _primary_engine_class(self) -> type[Engine]:
        """Engine's own declarations for the primary slot; the base class's
        defaults for a type nothing registered."""
        return self._registry.engine_class(self._profile.primary_engine.type) or Engine

    def _engine_spec_for(self, engine: str) -> EngineSpec | None:
        """None for a name in neither slot. The registry then hands back an empty
        reader, so the report says nothing rather than reading the primary's
        transcript and presenting another engine's numbers as this one's.
        """
        if not engine or engine == self._profile.primary_engine.type:
            return self._profile.primary_engine
        fallback = self._profile.fallback_engine
        if fallback is not None and engine == fallback.type:
            return fallback
        return None

    def _slow_reporter(self, settings: RuntimeSettings | None = None) -> SlowRequestReporter:
        # an empty troubleshoot_channel is valid config — the reporter just
        # skips past the threshold check in that case
        return SlowRequestReporter(
            publisher=self.publisher(),
            # Resolved per report, not bound here — see transcript_reader().
            readers=self.transcript_reader,
            calculator=TimeBreakdownCalculator(self._settings.assumed_tokens_per_sec),
            # built explicitly — the default has no session-context calculator,
            # so the usage row's "session" line would never appear
            usage_row_builder=UsageRowBuilder(
                self._settings.owner_only_channels,
                SessionContextCalculator(self._settings.context_limit),
            ),
            diagnostician=ElapsedDiagnostician(self._settings.sleep_gap_suspect_sec),
            formatter=SlowReportFormatter(self._settings.assumed_tokens_per_sec),
            settings=settings or self._settings,
            troubleshoot_channel=self._profile.troubleshoot_channel,
            measured_calculator=StreamBreakdownCalculator(),
            trace_reader=self._langfuse_trace_reader(),
        )

    def _langfuse_trace_reader(self) -> LangfuseTraceReader:
        command = self._settings.langfuse_query_command or DEFAULT_QUERY_COMMAND
        return LangfuseTraceReader(
            enabled=self._settings.langfuse_trace_enabled,
            command=command,
            timeout_sec=self._settings.langfuse_query_timeout_sec,
        )

    def roster_builder(self) -> RosterBuilder:
        """Not built in __init__ — that would make assembly itself require a
        Slack call, tying pre-startup checks to the network. Cached so the
        periodic refresher and direct calls write through the same instance.
        """
        def build() -> RosterBuilder:
            return RosterBuilder(
                self._client,
                self._profile.roster_file,
                handle_pattern=self._settings.roster_handle_pattern,
            )

        return self._once("_roster_builder", build)

    def roster_refresher(self) -> PeriodicRunner:
        """Doesn't start itself. Ingress and worker processes assemble the
        same Application, and if both refreshed the roster they'd write the
        same file concurrently — which process owns it is that process's
        call, not assembly's. Cached so the instance that gets started is
        the one that gets stopped, or stop() would leave an earlier thread running.
        """
        def build() -> PeriodicRunner:
            return PeriodicRunner(
                self.roster_builder().refresh,
                self._settings.roster_refresh_sec,
                name="roster",
            )

        return self._once("_roster_refresher", build)

    def owner_only_audit_runner(self) -> PeriodicRunner:
        """Checks that owner-only declarations still match real members. Ingress only:
        several workers would send the same warning repeatedly.
        """
        audit = OwnerOnlyChannelAudit(
            channels=sorted(self._settings.owner_only_channels),
            owner_user_id=self._profile.owner_user_id,
            # Controllers hold the same top-level rights as the owner, and co-owners
            # are members of an owner-only channel in their own right, so both are
            # passed in and not flagged as outsiders.
            controller_user_ids=(
                *self._profile.controller_user_ids, *self._profile.co_owner_user_ids,
            ),
            list_members=self._channel_members,
            # Slack's member list gives bots as user IDs too; only users.info's is_bot
            # tells a person from a bot.
            is_bot=self._is_bot_user,
            notify=self._notify_owner if self._profile.owner_user_id else None,
            user_name=self._names.resolve,
            channel_name=self._channel_names().resolve,
        )
        return PeriodicRunner(
            audit.check,
            self._settings.owner_only_audit_interval_sec,
            name="owner_only_audit",
        )

    def usage_check_runner(self) -> PeriodicRunner:
        """Runs the operator-registered usage check command periodically. Ingress only:
        running it per worker would repeat the same notice.
        """
        check = UsageCheck(
            self._profile.usage_check_command,
            self._usage_check_run,
            timeout_sec=self._settings.usage_check_timeout_sec,
        )
        return PeriodicRunner(
            check.check_once,
            self._settings.usage_check_interval_sec,
            name="usage_check",
            initial_delay_sec=USAGE_CHECK_FIRST_DELAY_SEC,
        )

    def _channel_members(self, channel: str) -> list[str]:
        members: list[str] = []
        cursor = ""
        while True:
            response = self.client.conversations_members(
                channel=channel, limit=200, cursor=cursor or None
            )
            members.extend(response.get("members", []))
            cursor = (response.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                return members

    def _is_bot_user(self, user_id: str) -> bool:
        # A failed lookup counts as a bot: read as a person, every failure would raise a
        # violation notice each cycle with nothing to fix.
        try:
            user = self.client.users_info(user=user_id).get("user") or {}
        except Exception as exc:  # noqa: BLE001
            log.warning("사용자 조회 실패, 봇으로 본다 : %s : %s", user_id, exc)
            return True
        return bool(user.get("is_bot") or user.get("id") == "USLACKBOT")

    def connection_watch(self) -> SocketErrorWatch:
        """SocketErrorWatch is a logging.Handler; attaching it to loggers is
        assembly's job, not the watch's own — without this, socket drops go
        uncounted, and a dormant watch looks identical to no watch at all.

        Attaches to both slack_sdk and slack_bolt loggers since SlackGateway
        takes an injected connector and could be wired to either.
        """
        def build() -> SocketErrorWatch:
            watch = SocketErrorWatch()
            for name in SOCKET_LOGGERS:
                logging.getLogger(name).addHandler(watch)
            return watch

        return self._once("_connection_watch", build)

    def health_monitor(self, restart: Callable[[str], None]) -> HealthMonitor:
        # restart isn't performed here — killing the process is a real side
        # effect, so only the reason is handed to the restart callback
        return HealthMonitor(
            watch=self.connection_watch(),
            reachable=self._slack_reachable,
            restart=restart,
            settings=self._settings,
        )

    def health_runner(self, restart: Callable[[str], None]) -> PeriodicRunner:
        """Without this runner, socket errors could pile up forever without
        ever triggering a restart. The monitor is cached, not rebuilt per
        tick, because it tracks its down-since timestamp internally —
        recreating it would make a recovered connection look like it never went down.
        """
        def build() -> PeriodicRunner:
            monitor = self.health_monitor(restart)
            return PeriodicRunner(
                monitor.check,
                self._settings.health_interval_sec,
                name="health",
            )

        return self._once("_health_runner", build)

    def attachments(self) -> AttachmentStore:
        # cached so ingress and the cleanup runner share the same store —
        # otherwise they could point at different directories, and an
        # anonymous instance would give cleanup nothing to reference
        def build() -> AttachmentStore:
            return AttachmentStore(
                attach_dir=self._profile.attach_dir,
                token_provider=self._token_provider,
                downloader=self._download,
            )

        return self._once("_attachments", build)

    def attachment_cleanup_runner(self) -> PeriodicRunner:
        # without this, downloaded attachments accumulate forever
        return PeriodicRunner(
            self._cleanup_attachments,
            self._settings.attachment_cleanup_interval_sec,
            name="attachment_cleanup",
        )

    def _cleanup_attachments(self) -> None:
        self._attachment_log.record(self.attachments().cleanup())

    def catchup_retry_runner(self, worker: Worker) -> PeriodicRunner:
        return self._catchup_wiring.retry_runner(worker)

    def connection_epochs(self) -> SqliteConnectionEpochs:
        """One ledger per process: the liveness-write interval is instance
        state, so extra instances would multiply the writes."""
        def build() -> SqliteConnectionEpochs:
            # Wall clock on purpose: this ledger is read by another process,
            # and self._clock is monotonic, whose origin differs per process.
            return SqliteConnectionEpochs(self._database)

        return self._once("_connection_epochs", build)

    def connection_catchup_coordinator(self, worker: Worker) -> ConnectionCatchupCoordinator:
        return self._catchup_wiring.connection_coordinator(worker)

    def connection_catchup_runner(self, worker: Worker) -> PeriodicRunner:
        return self._catchup_wiring.connection_runner(worker)

    def startup_catchup_runner(self, worker: Worker) -> PeriodicRunner:
        return self._catchup_wiring.startup_runner(worker)

    def channel_join_runner(self) -> PeriodicRunner:
        """Joins the `"join": true` channels once at start.

        Pinned to the ingress, which runs once, so several workers don't each
        call conversations.join. The interval only spaces the one pass from
        the no-op ticks after it.
        """
        once = StartupCatchup(
            lambda: join_registered_channels(self._client, self._channels, audit=self.audit().record),
            passes=1,
        )
        return PeriodicRunner(once.tick, 3600.0, name="channel_join")

    def outage_tracker(self) -> OutageTracker:
        return self._catchup_wiring.outage_tracker()

    def _catchup_retry_tick(self, worker: Worker) -> None:
        self._catchup_wiring.retry_tick(worker)

    def ingress_services(self, restart: Callable[[str], None]) -> ServiceGroup:
        """Health check only runs here since the socket connection lives only
        in this process. Roster refresh is also pinned to ingress — multiple
        workers can run at once, and refreshing from there would mean
        several processes writing the same file concurrently.
        """
        return ServiceGroup(
            [
                self.health_runner(restart),
                self.roster_refresher(),
                self.owner_only_audit_runner(),
                self.usage_check_runner(),
                self.attachment_cleanup_runner(),
                self.pending_report_runner(),
                self.guard_deny_notify_runner(),
                self.stale_review_runner(),
                self.channel_join_runner(),
                *self.plugin_job_runners("ingress"),
            ],
            name="ingress",
            watch_interval_sec=self._settings.service_watch_interval_sec,
            notify=self._notify_owner if self._profile.owner_user_id else None,
        )

    def worker_services(self, worker: Worker) -> ServiceGroup:
        # catchup retry enqueues onto this specific worker's queue, hence the worker argument
        return ServiceGroup(
            [
                self.state_snapshot_runner(),
                self.watch_runner(hold=worker.holding_claims),
                self.watch_result_cleanup_runner(),
                self.job_purge_runner(),
                self.epoch_purge_runner(),
                self.admin_claim_purge_runner(),
                self.admin_claim_reclaim_runner(),
                self.startup_catchup_runner(worker),
                self.connection_catchup_runner(worker),
                self.catchup_retry_runner(worker),
                self.pending_report_runner(),
                self.learning_batch_runner(),
                self.stale_reclaim_runner(worker),
                *self.shadow_runners(),
                *self.plugin_job_runners("worker"),
                *self.dm_report_runners(),
            ],
            name="worker",
            watch_interval_sec=self._settings.service_watch_interval_sec,
            notify=self._notify_owner if self._profile.owner_user_id else None,
        )

    def self_restarter(self, exit_process: Callable[[int], None] | None = None) -> SelfRestarter:
        # only notifies when an owner is configured — otherwise there's
        # nowhere to send it, so the reason just goes to the log
        return SelfRestarter(
            notify=self._notify_owner if self._profile.owner_user_id else None,
            inflight_count=lambda: self.inflight.count,
            grace_sec=self._settings.shutdown_grace_sec,
            exit_process=exit_process,
            on_shutdown_start=self.mark_shutting_down,
        )

    def _slack_reachable(self) -> bool:
        try:
            self._client.auth_test()
            return True
        except Exception:  # noqa: BLE001 — any exception here means unreachable, by design
            return False

    @property
    def identity(self) -> BotIdentity:
        # shared by every component that needs is-self-message checks —
        # building it per-component would multiply the API calls and let one
        # failure produce an inconsistent verdict
        def build() -> BotIdentity:
            return SlackBotIdentity(
                self._client,
                clock=self._clock,
                retry_interval_sec=self._settings.identity_retry_interval_sec,
            )

        return self._once("_identity", build)

    def _is_self_message(self, msg: Any) -> bool:
        return self.identity.is_self(msg)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._roster_refresher is not None:
            # without stopping it, the daemon thread keeps calling Slack until process exit
            self._roster_refresher.stop()
        if self._connection_watch is not None:
            # without removing it, handlers pile up on the logger across
            # process restarts and the same log line gets double-counted
            for name in SOCKET_LOGGERS:
                logging.getLogger(name).removeHandler(self._connection_watch)
        self._database.close()

