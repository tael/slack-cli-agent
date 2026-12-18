"""Assembly of the DM area: replies to colleagues, refused-DM records and the
daily DM report."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from slack_cli_agent.slack.call_errors import SLACK_CALL_ERRORS

from ...auth.policy import DEFAULT_EFFORT
from ...auth.principal import Principal, TrustLevel
from ...config.channel import TOOL_ENFORCEMENT_STRICT
from ...dm.daily_report import DmDailyReport
from ...dm.history import DmHistory
from ...dm.prompts import (
    DEFAULT_REPLY_SYSTEM,
    DEFAULT_REPORT_SYSTEM,
    REPLY_FILE,
    REPORT_FILE,
    load_prompt,
)
from ...dm.service import DmReplyService
from ...engine.base import CallOrigin, EngineRequest, EngineResponse
from ...engine.capability import ExecutionRequirements, ToolRestriction
from ...engine.tool_selection import ToolSelection
from ...observability.audit import IncidentKind
from ...plugin.hooks import BackgroundJob, background_job_runner, engine_slot
from ..periodic import PeriodicRunner
from ..unregistered import UnregisteredNoticeLog

if TYPE_CHECKING:
    from ..application import Application

log = logging.getLogger(__name__)

#: Local file tools a non-owner's DM turn does not get.
_DM_LOCAL_FILE_TOOLS: frozenset[str] = frozenset({"Read", "Grep", "Glob"})

#: Server-name fragments of a browser server. A DM turn gets no browser tool,
#: reading ones included: the browser holds the owner's logins, and navigate
#: or tabs moves it.
_DM_BROWSER_MARKS: tuple[str, ...] = ("browser", "playwright")


def _is_browser_tool(name: str) -> bool:
    if not name.startswith("mcp__"):
        return False
    server, _, tool = name[len("mcp__"):].partition("__")
    return any(mark in server for mark in _DM_BROWSER_MARKS) or tool.startswith("browser_")


def dm_requirements(tools: ToolSelection) -> ExecutionRequirements:
    """Strict, never downgraded: a DM reaches anyone in the workspace, so a
    fallback engine that cannot hold the tool list must refuse rather than
    run. read-only codex leaves file reads open (credentials, owner records)
    and gemini enforces nothing. An allowlist asks for the server-scoped level,
    which claude holds with MCP tools on the list; asking for exact would
    block claude itself."""
    restriction = tools.restriction
    if restriction is ToolRestriction.EXACT_ALLOWLIST:
        restriction = ToolRestriction.SERVER_SCOPED_ALLOWLIST
    return ExecutionRequirements(
        tool_restriction=restriction,
        downgradable_axes=frozenset(),
        policy=TOOL_ENFORCEMENT_STRICT,
    )


class DmWiring:
    def __init__(self, app: Application) -> None:
        self._app = app

    def reply_service(self) -> DmReplyService | None:
        """None unless `dm_reply` is on and an owner is set: without an owner
        nobody would see the full copy of what a colleague was told."""
        app = self._app
        if not app._settings.dm_reply or not app._profile.owner_user_id:
            return None
        return app._once("_dm_reply", self._build_reply_service)

    def _build_reply_service(self) -> DmReplyService:
        app = self._app
        notice_log = UnregisteredNoticeLog(app._profile.paths.unregistered_channels)
        return DmReplyService(
            run_turn=app._run_dm_turn,
            post=lambda channel, text: app.publisher().post(channel, "", text, False),
            audit=app.audit().record,
            notices=app._notices,
            daily_limit=app._settings.dm_daily_limit,
            notify_owner=app._notify_owner,
            slot=engine_slot(app.concurrency_slots(), app._settings.request_timeout_sec),
            context=lambda user: notice_log.recent_context(user, app._channels.is_registered),
            history=DmHistory(app._client),
            probe_warn_at=app._settings.dm_probe_warn_at,
        )

    def reply_callback(self) -> Callable[[str, str, str], None] | None:
        service = self._app.dm_reply_service()
        return service.handle if service is not None else None

    def attempt_logged(self) -> bool:
        """Refused DMs are recorded instead of answered: `dm_reply` off,
        `dm_attempt_log` on and an owner to report to."""
        app = self._app
        return (
            not app._settings.dm_reply
            and app._settings.dm_attempt_log
            and bool(app._profile.owner_user_id)
        )

    def attempt_callback(self) -> Callable[[str, str, str], None] | None:
        """A refused DM with replies off: recorded when `dm_attempt_log` is on,
        answered with the profile's `dm_off_notice` when it has one. Without
        the notice the person gets nothing back and takes the bot for broken."""
        app = self._app
        if app._settings.dm_reply:
            return None
        logged = self.attempt_logged()
        notice = app._settings.dm_off_notice.strip()
        if not logged and not notice:
            return None
        record = app.audit().record if logged else None
        client = app._client

        def attempt(channel: str, user: str, text: str) -> None:
            notified = False
            if notice:
                try:
                    client.chat_postMessage(channel=channel, text=notice, unfurl_links=False)
                    notified = True
                except SLACK_CALL_ERRORS:  # the attempt is still recorded
                    log.exception("DM 응대 꺼짐 안내를 보내지 못했다 : %s", user)
            if record is not None:
                record(
                    IncidentKind.DM_ATTEMPT, user=user, channel=channel, question=text,
                    notified=notified,
                )

        return attempt

    def turn_tools(self, user: str, channel: str) -> ToolSelection:
        """The read-only selection a non-owner's DM turn gets: the lookup
        bundle and read-only MCP tools, no Skill, no browser tool, no bare
        write tool. Read, Grep and Glob are dropped: the local files hold the
        owner's own records. Nothing left is a ban, never an open turn."""
        principal = Principal(
            user_id=user, channel=channel, trust=TrustLevel.GENERAL, is_direct_message=True,
        )
        policy = self._app.tool_policy()
        names = [
            name for name in policy.tool_list_for(principal, readonly=True)
            if name not in _DM_LOCAL_FILE_TOOLS and not _is_browser_tool(name)
        ]
        if not names:
            return ToolSelection.forbid_all()
        return ToolSelection.from_names(names, lookups=policy.lookups_for(principal, readonly=True))

    def reply_system(self) -> str:
        """The DM guide plus the guards every non-owner turn carries
        (SensitiveGuardSection, NEVER_DISCLOSE). Appended after the guide, so
        a profile's dm_reply.md replaces the guide but cannot drop a guard; a
        missing guard file raises as in PromptComposer."""
        app = self._app
        guide = load_prompt(
            app._profile.paths.prompts, REPLY_FILE, DEFAULT_REPLY_SYSTEM, app._profile.display_name,
        )
        library = app._prompt_library()
        return "\n\n".join((
            guide, library.text("SENSITIVE_GUARD").strip(), library.text("NEVER_DISCLOSE").strip(),
        ))

    def workdir(self) -> Path:
        # Empty on purpose: the turn has no business with any bot file.
        workdir = self._app._profile.paths.root / "dm-work"
        workdir.mkdir(parents=True, exist_ok=True)
        return workdir

    def run_turn(self, prompt: str) -> EngineResponse:
        # The DM channel is not needed by the turn; the tool list is the same
        # for every non-owner DM.
        app = self._app
        tools = app.dm_turn_tools("", "D")
        return app.engine_invoker.invoke(EngineRequest(
            prompt=prompt,
            system_prompt=app.dm_reply_system(),
            # No session: every DM starts clean and leaves nothing to resume.
            session_id=None,
            resume=False,
            model=app._settings.dm_model or None,
            effort=DEFAULT_EFFORT,
            workdir=self.workdir(),
            tools=tools,
            requirements=dm_requirements(tools),
            trust_level=TrustLevel.GENERAL,
            request_id=f"dm-{time.time():.6f}",
        ))

    def run_report_turn(self, prompt: str) -> EngineResponse:
        app = self._app
        tools = ToolSelection.forbid_all()
        return app.engine_invoker.invoke(EngineRequest(
            prompt=prompt,
            system_prompt=load_prompt(
                app._profile.paths.prompts, REPORT_FILE, DEFAULT_REPORT_SYSTEM,
                app._profile.display_name,
            ),
            session_id=None,
            resume=False,
            model=app._settings.dm_model or None,
            effort=DEFAULT_EFFORT,
            workdir=self.workdir(),
            tools=tools,
            requirements=app.execution_policy.requirements_for(config=None, tools=tools),
            # GENERAL: the prompt carries colleagues' DM text, untrusted like
            # every other Slack input a background turn reads.
            trust_level=TrustLevel.GENERAL,
            request_id=f"dm-report-{time.time():.6f}",
        ), CallOrigin.BACKGROUND)

    def report_runners(self) -> list[PeriodicRunner]:
        """The daily DM report as a background job on the worker, so its
        engine call waits for the same slots as requests. Empty unless DM
        replies are on, or attempts are recorded with replies off."""
        app = self._app
        attempts_only = self.attempt_logged()
        if app.dm_reply_service() is None and not attempts_only:
            return []
        report = DmDailyReport(
            rows=app.audit().rows_between,
            run_turn=app._run_dm_report_turn,
            notify_owner=app._notify_admin,
            audit=app.audit().record,
            notices=app._notices,
            state_path=app._profile.paths.root / "dm_daily_report.json",
            run_hour=app._settings.dm_report_hour,
            skip_empty=attempts_only,
        )
        job = BackgroundJob(
            name="dm_daily_report", run=report.tick,
            interval_sec=app._settings.dm_report_interval_sec,
        )
        return [background_job_runner(
            "core:dm_daily_report", job, app.concurrency_slots(), app._settings.request_timeout_sec,
        )]
