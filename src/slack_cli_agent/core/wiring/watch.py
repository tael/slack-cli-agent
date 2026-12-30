"""Assembly of the watch area: the job queue, the result files, the periodic
check and the engine turns it runs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from ...auth.principal import Principal, TrustLevel, TurnTier
from ...config.channel import ChannelConfig, channel_is_rich, trusted_delegate_checker
from ...config.channel import channel_slug as slug_for
from ...engine.base import CallOrigin, EngineRequest, EngineResponse
from ...engine.tool_selection import ToolSelection
from ...prompt.sections import CompositionContext
from ...reliability.watch_github import github_status_note
from ...reliability.watch_processes import process_snapshot_note
from ...reliability.watchjobs import WatchJob, WatchJobQueue
from ...reliability.watchresult import WatchOutcome, WatchResultReader
from ...reliability.watchrunner import (
    FollowupSource,
    WatchJobChecker,
    extra_report_targets,
    extra_targets_note,
    watch_already_reported_prompt,
    watch_check_prompt,
    watch_supersede_prompt,
)
from ...slack.origin_alive import SlackOriginAliveChecker
from ...slack.thread_activity import SlackThreadActivity
from ..channel_kind import is_direct_message_channel
from ..periodic import PeriodicRunner
from ..pipeline import turn_reach

if TYPE_CHECKING:
    from ..application import Application


#: A short name like sonnet is only valid for an engine that takes Claude model
#: names, which the primary model's own name shows.
CLAUDE_MODEL_PREFIX = "claude"


class WatchWiring:
    def __init__(self, app: Application) -> None:
        self._app = app

    def jobs(self) -> WatchJobQueue:
        # Shared so registration, checking, and status reporting all see the
        # same instance; recreating it would work (storage is in the DB) but
        # would hide which paths touch it.
        app = self._app
        return app._once("_watch_jobs", lambda: WatchJobQueue(app._database))

    def results(self) -> WatchResultReader:
        """One reader for the whole bot. The directory is not workdir-relative,
        so there is a single place for the prompt note, the reader and the
        cleanup to agree on."""
        def build() -> WatchResultReader:
            reader = WatchResultReader(self._app._profile.paths.watch_out)
            reader.ensure_dir()
            return reader

        return self._app._once("_watch_results", build)

    def thread_activity(self) -> SlackThreadActivity:
        """The pre-post duplicate check's two reads. Shares identity and the
        transcript builder with the rest of the bot so "did I already reply"
        and "what was said" use the same self-detection and formatting."""
        app = self._app
        return SlackThreadActivity(
            client=app._client,
            identity=app.identity,
            transcript=app._transcript_builder(),
            settings=app._settings,
        )

    def checker(self) -> WatchJobChecker:
        # owner notification needs an owner to send to; the DM channel itself
        # is resolved at send time (see owner_dm_channel)
        app = self._app
        return WatchJobChecker(
            queue=app.watch_jobs(),
            run_check=app._watch_run_check,
            results=app.watch_results(),
            publisher=app.publisher(),
            channels=app._channels,
            settings=app._settings,
            reactions=app.reactions(),
            notify_owner=app._notify_owner if app._profile.owner_user_id else None,
            # checks/last_run are current state only. Without this there is no
            # record that a watch ever ran.
            audit=app.audit(),
            # The pre-post duplicate check. Both collaborators together, or the
            # check stays off and the report posts as always: the main answer
            # could land in the gap between a check starting and its report
            # posting, and both would reach the channel.
            thread_activity=app.thread_activity(),
            run_supersede_check=app._run_watch_supersede_check,
            # The already-reported verdict, in its own tool-less turn: the
            # thread text is not the registrant's, so it stays out of the
            # check turn that has read tools.
            run_reported_check=app._run_watch_reported_check,
            # A question deleted between registration and report would leave
            # the report in a thread that is no longer the asker's.
            origin_alive=SlackOriginAliveChecker(app._client),
            followups=FollowupSource(
                app.queue(), app._profile.owner_user_id,
                trusted_delegate_checker(app._profile.trusted_delegate_bots, app._channels.get),
            ),
        )

    def result_cleanup_runner(self) -> PeriodicRunner:
        # A run_id is issued per request, so work started without a watch tag --
        # or whose registration failed -- leaves result files nobody reads.
        # No completion path passes those, so this is the only trigger.
        return PeriodicRunner(
            self.result_cleanup_tick,
            self._app._settings.watch_result_cleanup_interval_sec,
            name="watch_result_cleanup",
        )

    def result_cleanup_tick(self) -> None:
        app = self._app
        removed = app.watch_results().cleanup(
            older_than_sec=app._settings.watch_result_retain_sec
        )
        app._watch_result_log.record(removed)

    def runner(self, hold: Callable[[], bool] | None = None) -> PeriodicRunner:
        # without this runner, watch jobs get registered but never checked.
        # `hold` skips a tick and stops a running one: a check is an engine turn
        # outside the claim loop, and one started after an apply request is cut
        # by the restart.
        check = self._app.watch_checker().check_once

        def tick() -> None:
            if hold is None or not hold():
                check(hold)

        return PeriodicRunner(
            tick,
            self._app._settings.watch_check_interval_sec,
            name="watch_jobs",
        )

    def run_check(self, job: WatchJob, outcome: WatchOutcome) -> EngineResponse:
        """Runs the check with a fresh session ID — the check happens well
        after registration, so the original conversation session may have
        expired, and resuming a dead session would just fail. Trust level is
        carried over from registration; downgrading it here would break
        lookups for jobs registered under owner trust.
        """
        app = self._app
        principal = _watch_principal(job, app._profile.owner_user_id)
        config = app._channels.get(job.channel)
        workdir = watch_workdir(job, config, app._profile.work_root)
        result_file = app.watch_results().path_for(job.run_id)
        prompt = watch_check_prompt(job.condition, outcome, str(result_file) if result_file else "")
        # The runner posts to any other thread the condition names; say so,
        # or the read-only turn reports that it lacked the right.
        prompt += extra_targets_note(extra_report_targets(job))
        # The turn has no shell, so the runner reads the process list for it.
        prompt += process_snapshot_note(
            job.condition,
            own_pid_files=(app._profile.state_dir / "worker.pid", app._profile.state_dir / "ingress.pid"),
            registered_at=job.created_at,
        )
        # A delegate's watch is registered as GENERAL, so trust alone would drop
        # the lookup its delegated turn could do itself.
        prompt += github_status_note(
            job.condition, job.trust, trusted_delegate=self._from_trusted_delegate(job),
        )
        watch_tools = ToolSelection.from_names(
            app.tool_policy().tool_list_for(
                principal, prompt=prompt, readonly=True, skills_enabled=False,
            ),
            lookups=app.tool_policy().lookups_for(principal, readonly=True),
        )
        request = EngineRequest(
            prompt=prompt,
            system_prompt="",
            # Left empty on purpose: the engine that ends up running this
            # check mints one in its own format.
            session_id=None,
            resume=False,
            model=self._check_model(principal, outcome),
            effort=app.access_policy.effort_for(principal, prompt),
            workdir=workdir,
            # readonly: the check only looks. Owner extras and Skill would let
            # this turn start new work, which `watch_check_prompt` forbids.
            # An empty list is not a ban -- it is the absence of one, so
            # nothing would be closed.
            tools=watch_tools,
            requirements=app.execution_policy.requirements_for(
                config=config, tools=watch_tools,
            ),
            # This check turn belongs to one watch run. Without it the audit
            # cannot say which watch a capability record came from.
            request_id=f"watch-{job.id}-{job.run_id}",
            readable_dirs=app.readable_dirs,
            trust_level=job.trust,
            # readonly tools, so the readonly tier: without it the check turn
            # has no tier note and no tier in its audit.
            turn_tier=TurnTier.READONLY.value,
        )
        return app.engine_invoker.invoke(
            self.with_prompt(request, principal, config, prompt),
            CallOrigin.BACKGROUND,
        )

    def _from_trusted_delegate(self, job: WatchJob) -> bool:
        app = self._app
        extra = job.extra or {}
        trusted = trusted_delegate_checker(app._profile.trusted_delegate_bots, app._channels.get)
        return trusted(job.channel, str(extra.get("user") or ""), str(extra.get("bot_id") or ""))

    def _check_model(self, principal: Principal, outcome: WatchOutcome) -> str:
        """The undecided check only looks and answers one tag, so it runs on
        the configured check model. The report after an exit status is the
        user-facing text and keeps the requester's model."""
        app = self._app
        override = app._settings.watch_check_model
        decided = outcome in (WatchOutcome.SUCCEEDED, WatchOutcome.FAILED)
        if override and not decided and app._profile.primary_engine.model.startswith(CLAUDE_MODEL_PREFIX):
            return override
        return app.access_policy.model_for(principal)

    def with_prompt(
        self, request: EngineRequest, principal: Principal,
        config: ChannelConfig | None, prompt: str,
    ) -> EngineRequest:
        app = self._app
        reads_only, acting = turn_reach(app.engine, request)
        return replace(request, system_prompt=app._composer().compose(CompositionContext(
            principal=principal,
            prompt=prompt,
            channel_mode=config.mode if config else "default",
            channel_slug=slug_for(principal.channel, config),
            is_rich=channel_is_rich(config),
            chat_level=config.chat if config else "normal",
            # This turn only looks: the registration guidance would tell it how
            # to start new work, which watch_check_prompt forbids.
            watch_check=True,
            turn_tier=request.turn_tier,
            turn_reads_only=reads_only,
            turn_acting_tools=acting,
        )))

    def run_supersede_check(self, job: WatchJob, transcript: str, draft: str) -> EngineResponse:
        """The verdict turn for the pre-post duplicate check. Pure judgment:
        the transcript and the draft are both in the prompt, so this turn
        reads nothing and writes nothing -- it only answers with one tag. No
        tools for that reason, which also keeps it from starting new work the
        way `watch_check_prompt` forbids for the check turn next to it.
        """
        return self._run_verdict(
            job, watch_supersede_prompt(job.condition, transcript, draft),
            f"watch-supersede-{job.id}-{job.run_id}",
        )

    def run_reported_check(self, job: WatchJob, transcript: str) -> EngineResponse:
        """The already-reported verdict before a check, tool-less for the same
        reason as the duplicate check: the transcript is anyone's text."""
        return self._run_verdict(
            job, watch_already_reported_prompt(job.condition, transcript),
            f"watch-reported-{job.id}-{job.run_id}",
        )

    def _run_verdict(self, job: WatchJob, prompt: str, request_id: str) -> EngineResponse:
        app = self._app
        principal = _watch_principal(job, app._profile.owner_user_id)
        config = app._channels.get(job.channel)
        workdir = watch_workdir(job, config, app._profile.work_root)
        # forbid_all, not from_names([]): no names means unrestricted, which
        # handed a non-owner job's thread to a turn with every tool open.
        no_tools = ToolSelection.forbid_all()
        request = EngineRequest(
            prompt=prompt,
            system_prompt="",
            session_id=None,
            resume=False,
            model=app.access_policy.model_for(principal),
            # The condition, not the prompt: the prompt carries thread text,
            # and a participant's "ultrathink" would raise the effort.
            effort=app.access_policy.effort_for(principal, job.condition),
            workdir=workdir,
            tools=no_tools,
            requirements=app.execution_policy.requirements_for(
                config=config, tools=no_tools,
            ),
            request_id=request_id,
            readable_dirs=app.readable_dirs,
            trust_level=job.trust,
            turn_tier=TurnTier.READONLY.value,
        )
        # Same composition as the check turn: registration guidance would tell
        # it how to start new work, which this judgment turn has no business doing.
        return app.engine_invoker.invoke(
            self.with_prompt(request, principal, config, prompt),
            CallOrigin.BACKGROUND,
        )


def _watch_principal(job: WatchJob, owner_user_id: str) -> Principal:
    return Principal(
        user_id=watch_owner_id(job, owner_user_id),
        channel=job.channel,
        trust=job.trust,
        is_direct_message=is_direct_message_channel(job.channel),
    )


def watch_workdir(job: WatchJob, config: ChannelConfig | None, work_root: Path) -> Path:
    """Where the check turn runs.

    The registration-time directory wins: the work being watched left its
    result there, and the channel config may have moved since. A row with no
    recorded directory falls back.
    """
    if job.workdir:
        return Path(job.workdir)
    if config and config.workdir:
        return config.workdir.resolve()
    return work_root.resolve()


def watch_owner_id(job: WatchJob, owner_user_id: str) -> str:
    """The registrant if still recorded, else the primary owner ID."""
    if job.trust is not TrustLevel.OWNER:
        return ""
    return str((job.extra or {}).get("user") or owner_user_id)
