"""Assembly of the request pipeline and the hooks it calls back into."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ...auth.delegation import DelegationRecorder
from ...config.settings import RuntimeSettings
from ...engine.transcript import (
    BlockedToolCall,
)
from ...guard import lite_change
from ...guard.figurative import FigurativeGuard
from ...guard.payment_config import PaymentGuardConfig
from ...guard.plan_start import plan_path
from ...observability.blocked_selfheal import (
    OFF_ENV as BLOCKED_SELFHEAL_OFF_ENV,
)
from ...observability.blocked_selfheal import BlockedToolSelfHeal, HealOutcome
from ...observability.command_fail_notify import CommandFailNotifier
from ...observability.langfuse_stage_spans import StageSpanPublisher
from ...observability.langfuse_trace import LangfuseTraceReader
from ...observability.request_timing import RequestTimingCalculator
from ...observability.slow_report import (
    ElapsedDiagnostician,
    SessionContextCalculator,
    SlowReportFormatter,
    SlowRequestReporter,
    TimeBreakdownCalculator,
    UsageRowBuilder,
)
from ...observability.worker_usage import ToolCapResolver
from ...routing.route_activation import RouteActivation
from ...session.awaiting import SqliteAwaitingStore
from ...session.manager import SessionManager
from ...session.store import SqliteSessionStore
from ...slack.generated_images import SlackGeneratedImagePoster
from ...slack.origin_alive import SlackOriginAliveChecker
from ...slack.review_ports import (
    SlackPermalinks,
)
from ...slack.tool_post import SlackToolPostMerger
from ...slack.transcribe import Transcriber
from .. import pipeline_deps as deps
from ..auto_resume import build_auto_resume
from ..fast_ack_wiring import ack_claims_for
from ..greeting_wiring import greeting_call_for
from ..pipeline import RequestPipeline
from ..thread_ledger import ThreadLedger

if TYPE_CHECKING:
    from ..application import Application

log = logging.getLogger(__name__)


class PipelineWiring:
    def __init__(self, app: Application) -> None:
        self._app = app

    def pipeline(self) -> RequestPipeline:
        app = self._app

        def build() -> RequestPipeline:
            return RequestPipeline(
                plan=deps.PlanOptions(
                    # 0 when the profile turned the flow off.
                    plan_gate_responses=app._settings.plan_gate_responses if app._settings.plan_flow else 0,
                    plan_intake=app._settings.plan_intake, plan_refine=app._settings.plan_refine,
                    plan_intake_inject=app._settings.plan_intake_inject, plan_steps=app._settings.plan_steps,
                    plan_intake_check=app._settings.plan_intake_check,
                    plan_skills_dir=app._profile.paths.skills, plan_intake_schema=app._settings.plan_intake_schema,
                    plan_output_check=app._settings.plan_output_check,
                    # The plan file's workflow classification goes to the request row (record only).
                    plan_result=app._read_plan_result, transcript_file=app._transcript_file_path,
                    plan_prestart=app._settings.plan_prestart, plan_effort=app._settings.plan_effort,
                    plan_prestart_wait=app._settings.plan_prestart_wait,
                    lite_open=app._settings.lite_open, main_direct_reads=app._settings.main_direct_reads,
                    lite_change_env=lite_change.env_for(
                        app._settings.lite_change_open, {"channels.json": app._profile.paths.channels}, sys.executable,
                    ),
                    route=RouteActivation.from_names(
                        app._settings.route_active,
                        lite_change.env_for(True, {"channels.json": app._profile.paths.channels}, sys.executable),
                    ),
                ),
                ack=deps.AckOptions(
                    intake_ack=app._settings.intake_ack, intake_ack_after_sec=app._settings.intake_ack_after_sec,
                    main_ack=app._settings.main_ack, ack_claims=ack_claims_for(app._settings, app._profile.paths),
                ),
                inspect=deps.TurnInspection(
                    turn_tools=app._turn_tool_names, turn_subagents=app._turn_subagent_names,
                    turn_tool_usage=app._turn_tool_usage, turn_failed_tools=app._turn_failed_tools,
                    turn_model=app._turn_model_name, codex_review=app._codex_review_source(),
                    # Resolved per request like the slow report: the engine that
                    # answered decides the transcript format.
                    request_timing=RequestTimingCalculator(app.transcript_reader),
                    slow_reporter=app._slow_reporter(), blocked_selfheal=app._selfheal_blocked_tools,
                    command_fail_notify=app._notify_command_failures,
                ),
                watch=deps.WatchPorts(
                    watch_queue=app.watch_jobs(), watch_results=app.watch_results(),
                    watch_eta_sec=app._settings.watch_job_min_gap_sec + app._settings.watch_check_interval_sec,
                ),
                records=deps.Records(
                    response_archive=app.response_archive(),
                    thread_ledger=ThreadLedger(app._profile.paths.root / "ledgers"), progress=app.progress(),
                    stage_spans=StageSpanPublisher.from_settings(app._settings),
                ),
                people=deps.PeopleLookups(
                    name_resolver=app.user_namer(),
                    # AskerSection's bot-only branch. Shares the resolver the
                    # output BotMentionGuard uses, so one lookup serves both.
                    asker_is_bot=app._bot_users.is_bot, mention_table=app._names.name_table,
                    # built lazily rather than as a field — eagerly building it here would
                    # look up the bot user ID, making assembly alone call out to Slack
                    participants=lambda channel, thread_ts: app._participants().of(channel, thread_ts),
                    linked_threads=lambda text, channel, attachments, as_owner, thread_ts: (
                        app._linked_threads().of(text, channel, attachments, as_owner=as_owner, self_thread=thread_ts)
                    ),
                ),
                delivery=deps.ReplyDelivery(
                    late_addendum=app._late_addendum(), origin_alive=SlackOriginAliveChecker(app._client),
                    tool_post_merger=SlackToolPostMerger(
                        app._client,
                        is_self=lambda msg: app.identity.is_self(msg),
                        update=lambda channel, ts, text, rich: app.publisher().update(channel, ts, text, rich),
                        audit=app.audit().record,
                    ),
                    generated_images=SlackGeneratedImagePoster(
                        app._client, image_home_for=app._image_home_for, audit=app.audit().record,
                    ),
                    consumption=app.consumption,
                    # This bot hands work to another bot through the ledger
                    # that bot reads. Off unless the profile names the file.
                    delegation_recorder=(
                        DelegationRecorder(app._profile.delegation_record, delegator=app._profile.name)
                        if app._profile.delegation_record is not None else None
                    ),
                    require_recipient=app._settings.require_recipient,
                    # Persists the per-thread "waiting on a decision" flag so a
                    # short approval arriving hours later still reads as an
                    # answer and not a stray reaction — see session/awaiting.py.
                    awaiting=SqliteAwaitingStore(app._database),
                    # Transcribed in the worker: on the intake path it would hold up the
                    # socket handler.
                    transcriber=Transcriber(),
                ),
                policy=deps.TurnPolicy(
                    greeting=greeting_call_for(app),
                    tool_policy=app.tool_policy(),
                    # Picks the MCP servers to attach from the request kind; empty attaches all.
                    mcp_routing=app._settings.mcp_routing, turn_token_warn=app._settings.turn_token_warn,
                    pending_ledger=app._settings.pending_ledger,
                    payment_guard_env=PaymentGuardConfig.from_mapping(app._settings.payment_guard).to_env_value(),
                    auto_resume=build_auto_resume(
                        app._settings, app.audit(), app.queue(), app._profile.state_dir, app._turn_progress,
                    ),
                    request_timeout_sec=app._settings.request_timeout_sec, retrieval_config=app._retrieval_config,
                    post_corrector=(
                        FigurativeGuard(app._settings, is_chat=app._is_chat_channel)
                        if app._settings.figurative_check and app._settings.figurative_after_post
                        else None
                    ),
                    figurative_env=(
                        app._figurative_env
                        if app._settings.figurative_check and app._settings.figurative_in_stop_hook
                        and not app._settings.figurative_after_post
                        else None
                    ),
                ),
                core=deps.PipelineCore(
                    access_policy=app.access_policy, transcript_builder=app._transcript_builder(),
                    prompt_composer=app._composer(),
                    session_manager=SessionManager(
                        SqliteSessionStore(app._database),
                        app._settings,
                        # Session ID format is per engine. Minting it out here makes
                        # all three happen to agree on UUID.
                        new_session_id=app.engine.new_session_id,
                    ),
                    engine=app.engine, invoker=app.engine_invoker, guard_pipeline=app._guards(),
                    publisher=app.publisher(), audit=app.audit(), channels=app._channels,
                    reactions=app.reactions(),
                ),
                facts=deps.ProfileFacts(
                    default_workdir=app._profile.work_root, light_workdir=app._profile.light_workdir,
                    readable_dirs=app.readable_dirs, owner_user_id=app._profile.owner_user_id,
                    co_owner_user_ids=app._profile.co_owner_user_ids, call_names=app._profile.call_names,
                    other_bot_names=app._profile.other_bot_names,
                    owner_elapsed_footer=app._profile.owner_elapsed_footer, restart_env=app.restart_guard_env(),
                    steering_dir=app._profile.paths.steering if app._settings.mid_turn_steering else None,
                ),
                seams=deps.Seams(),
            )

        return app._once("_pipeline", build)

    def blocked_selfheal_service(self) -> BlockedToolSelfHeal | None:
        """The self-heal service, or None when off. Rebuilt per turn so a
        channels.json edit (owner_only) takes effect without a restart; the
        dedup state lives in a file, so a fresh instance still sees prior
        alerts. Gated on the troubleshoot channel being owner-only, as the
        alert can quote request-derived tool input (same rule as slow_report)."""
        app = self._app
        if os.environ.get(BLOCKED_SELFHEAL_OFF_ENV, "").strip() == "0":
            return None
        channel = app._profile.troubleshoot_channel
        if not channel or channel not in app._settings.owner_only_channels:
            return None
        return BlockedToolSelfHeal(
            troubleshoot_channel=channel,
            post=lambda ch, thread, text, rich: app.publisher().post(ch, thread, text, rich),
            permalink=SlackPermalinks(app._client).permalink,
            channel_name=app._channel_names(),
            heal=self.blocked_heal,
            state_path=app._profile.paths.root / "blocked_selfheal.json",
        )

    def blocked_heal(self, prompt: str) -> HealOutcome | None:
        """Runs one owner-trust turn to resolve a blocked call, then reads that
        turn's own blocked calls so they can be left in the alert thread."""
        app = self._app
        start = time.time()
        try:
            response = app._review_engine(postmortem=True).run(
                prompt, None, False, None, "blocked-heal", requester=None,
            )
        except Exception:
            log.warning("차단 해소 턴 실행 실패", exc_info=True)
            return None
        blocked: tuple[BlockedToolCall, ...] = ()
        if response.ok and response.session_id:
            blocked = app._turn_blocked_calls(
                response.engine or app.engine.name, response.session_id, None, start,
            ) or ()
        return HealOutcome(text=(response.body or "").strip(), blocked=blocked)

    def selfheal_blocked_tools(
        self, engine: str, session_id: str, workdir: Path | None, start: float,
        origin_channel: str, origin_ts: str,
    ) -> None:
        """Pipeline hook: alert and heal the tools this turn had blocked."""
        app = self._app
        service = self.blocked_selfheal_service()
        if service is None:
            return
        blocked = app._turn_blocked_calls(engine, session_id, workdir, start)
        if not blocked:
            return
        service.handle(blocked, origin_channel=origin_channel, origin_ts=origin_ts)

    def notify_command_failures(
        self, engine: str, session_id: str, workdir: Path | None, start: float,
        origin_channel: str, origin_ts: str,
    ) -> None:
        """Pipeline hook: tell the admin channel about commands that failed
        repeatedly for the same reason in this turn."""
        app = self._app
        notifier = CommandFailNotifier(state_dir=app._profile.state_dir, post=app._post_admin_threaded)
        if not notifier.enabled:
            return
        find = getattr(app._footer_reader(engine, workdir), "turn_failed_calls", None)
        failures = find(session_id, start) if find else None
        if not failures:
            return
        notifier.handle(
            failures, channel=origin_channel, thread_ts=origin_ts, turn_id=f"{session_id}@{int(start)}",
        )

    def read_plan_result(
        self, engine: str, session_id: str, workdir: Path | None = None,
    ) -> dict[str, Any] | None:
        """The planner's plan file (guard/plan_start) for a session, or None."""
        app = self._app
        path = app._transcript_file_path(engine, session_id, workdir)
        if path is None:
            return None
        try:
            data = json.loads(plan_path(str(path)).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def image_home_for(self, engine: str) -> Path | None:
        """Home of the slot that answered when its engine writes generated
        images there, else None. A spec without home_dir runs the engine under
        its default home."""
        app = self._app
        spec = app._engine_spec_for(engine)
        cls = app._registry.engine_class(spec.type) if spec is not None else None
        if spec is None or cls is None or not cls.writes_generated_images:
            return None
        if spec.home_dir is not None:
            return spec.home_dir
        return Path.home() / cls.default_home if cls.default_home else None

    def slow_reporter(self, settings: RuntimeSettings | None = None) -> SlowRequestReporter:
        app = self._app
        # an empty troubleshoot_channel is valid config — the reporter just
        # skips past the threshold check in that case
        return SlowRequestReporter(
            publisher=app.publisher(),
            # Resolved per report, not bound here — see transcript_reader().
            readers=app.transcript_reader,
            calculator=TimeBreakdownCalculator(app._settings.assumed_tokens_per_sec),
            # built explicitly — the default has no session-context calculator,
            # so the usage row's "session" line would never appear
            usage_row_builder=UsageRowBuilder(
                app._settings.owner_only_channels,
                SessionContextCalculator(app._settings.context_limit),
            ),
            diagnostician=ElapsedDiagnostician(app._settings.sleep_gap_suspect_sec),
            formatter=SlowReportFormatter(app._settings.assumed_tokens_per_sec),
            settings=settings or app._settings,
            troubleshoot_channel=app._profile.troubleshoot_channel,
            trace_reader=LangfuseTraceReader.from_settings(app._settings),
            tool_cap_of=ToolCapResolver(app._profile.paths.agents),
        )
