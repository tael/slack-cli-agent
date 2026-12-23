"""Assembly of the Slack-facing ports, publisher, queue and lookups."""

from __future__ import annotations

import logging
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from ...engine.claude_interactive.exit_handoff import COST_BACKFILL
from ...jobs.queue import SqliteJobQueue
from ...observability.audit import COST_BACKFILL_KIND, AuditLog
from ...observability.eta import EtaHistory
from ...observability.progress import ProgressCoordinator, ProgressSink, channel_progress_card_enabled
from ...prompt.linked_threads import LinkedThreadNote
from ...render.blocks import BlockBuilder
from ...render.markdown import MarkdownConverter
from ...render.splitter import ContentSplitter
from ...render.verifier import SplitVerifier
from ...slack.attachments import DownloadResult
from ...slack.call_errors import SLACK_CALL_ERRORS
from ...slack.channel_names import ChannelNameResolver
from ...slack.download import HttpDownloader
from ...slack.history import HistoryReader
from ...slack.history_port import SlackHistoryPort
from ...slack.late_addendum import LateAddendumChecker
from ...slack.linked_threads import LinkedThreadReader
from ...slack.names import UserNamer
from ...slack.participants import ThreadParticipants
from ...slack.progress import (
    FallbackProgressSink,
    SlackAgentStatusProgressSink,
    SlackProgressSink,
    SlackTaskCardProgressSink,
    StatusWithCardProgressSink,
    StepsOnlyProgressSink,
)
from ...slack.publisher import MessagePublisher
from ...slack.reactions import (
    ReactionMarker,
)
from ...slack.transcript import TranscriptBuilder

if TYPE_CHECKING:
    from ..application import Application

log = logging.getLogger(__name__)


class SlackPortsWiring:
    def __init__(self, app: Application) -> None:
        self._app = app

    def restart_guard_env(self) -> dict[str, str]:
        """What the self-restart guard needs to send a turn to the marker:
        this profile's apply-request path and the launchd labels of its own
        services. Without it the guard's hint carries no path to write to."""
        app = self._app
        request, _running = app._profile.paths.apply_requests
        return {
            "RESTART_GUARD_MARKER": str(request),
            # The base label is a prefix of every service label, so a kill
            # naming any of them (or the job family) is caught.
            "RESTART_GUARD_LABELS": app._profile.launch_label,
            # Exact service labels: launchctl is denied only against these, so
            # a turn can still register or kick its own side jobs
            # (local.deagent.autoupdate).
            "RESTART_GUARD_SERVICES": ",".join(f"{app._profile.launch_label}.{svc}" for svc in ("worker", "ingress")),
        }

    def reactions(self) -> ReactionMarker:
        app = self._app

        def build() -> ReactionMarker:
            return ReactionMarker(app._client)

        return app._once("_reactions", build)

    def audit(self) -> AuditLog:
        """One instance shared by the pipeline and the publisher. Separate
        instances would split the same run across two jsonl handles."""
        app = self._app

        def build() -> AuditLog:
            log = AuditLog(app._database, app._profile.paths.audit_log)
            # A cost table found after the reply went out is written from the background exit.
            COST_BACKFILL.sink = partial(log.record, COST_BACKFILL_KIND)
            return log

        return app._once("_audit", build)

    def publisher(self) -> MessagePublisher:
        app = self._app

        def build() -> MessagePublisher:
            blocks = BlockBuilder(app._profile.display_name)
            return MessagePublisher(
                client=app._client,
                settings=app._settings,
                markdown=MarkdownConverter(),
                splitter=ContentSplitter(app._settings, blocks),
                verifier=SplitVerifier(app._settings),
                blocks=blocks,
                bot_display_name=app._profile.display_name,
                audit=app.audit().record,
                backup_dir=app._profile.paths.format_originals,
            )

        return app._once("_publisher", build)

    def progress(self) -> ProgressCoordinator:
        """Progress display, built for every bot. Which channels actually get
        one is the `progress` flag in channels.json, read per request.

        The agent status shows whenever progress is on. The task card is a
        separate `progress_card` channel setting and appears at the first step
        of work; the rewrite sink replaces the card, so a workspace that rejects
        task_card still gets the plain step lines."""
        app = self._app

        def card_factory(channel: str, thread_ts: str) -> Callable[[], ProgressSink]:
            # The finished card stays with its steps expanded; its title names
            # it the step record, not a second answer.
            return lambda: StepsOnlyProgressSink(FallbackProgressSink(
                lambda: SlackTaskCardProgressSink(app._client, channel, thread_ts, app._profile.display_name),
                lambda: SlackProgressSink(app._client, channel, thread_ts, app._profile.display_name),
            ))

        def sink_factory(channel: str, thread_ts: str, _user: str) -> ProgressSink:
            with_card = channel_progress_card_enabled(app._channels.get(channel))
            return StatusWithCardProgressSink(
                lambda: SlackAgentStatusProgressSink(app._client, channel, thread_ts),
                card_factory(channel, thread_ts) if with_card else None,
            )

        def build() -> ProgressCoordinator:
            return ProgressCoordinator(
                settings=app._settings,
                sink_factory=sink_factory,
                log_dir=app._profile.paths.progress,
                audit=app.audit().record,
            ).with_eta_history(EtaHistory(app._profile.paths.audit_log))

        return app._once("_progress", build)

    def user_namer(self) -> UserNamer:
        """What to call a user id. Every place that shows a name shares this
        one object, so the same person cannot appear under two names in one
        transcript.

        The bot user ID it compares against is read per call, not here --
        resolving it during assembly would make wiring alone call Slack.
        """
        app = self._app

        def build() -> UserNamer:
            return UserNamer(
                app._names,
                identity=app.identity,
                bot_display_name=app._profile.display_name,
                owner_user_id=app._profile.owner_user_id,
            )

        return app._once("_user_namer", build)

    def transcript_builder(self, client: Any = None) -> TranscriptBuilder:
        app = self._app
        return TranscriptBuilder(
            client=app._client if client is None else client,
            settings=app._settings,
            notices=app._notices,
            name_resolver=app.user_namer(),
            group_resolver=app._group_names,
            identity=app.identity,
            bot_display_name=app._profile.display_name,
            owner_user_id=app._profile.owner_user_id,
        )

    def late_addendum(self) -> LateAddendumChecker:
        app = self._app
        # reuses the shared history adapter so history-fetch rate limiting stays centralized
        return LateAddendumChecker(
            app._history_port(),
            app._notices,
            app.user_namer(),
            app._settings,
            identity=app.identity,
            bot_display_name=app._profile.display_name,
            owner_user_id=app._profile.owner_user_id,
            group_resolver=app._group_names,
        )

    def participants(self) -> ThreadParticipants:
        """Shares the _history_port adapter so history-fetch rate limiting stays
        centralized — otherwise Slack can start returning empty results.
        """
        app = self._app
        return ThreadParticipants(
            app._history_port(),
            app.user_namer(),
            app.identity.user_id,
            limit=app._settings.history_max_msgs,
            group_resolver=app._group_names.resolve,
        )

    def linked_threads(self) -> LinkedThreadNote:
        """Reuses _transcript_builder so a linked thread is formatted exactly
        like the current one — a second formatter here would drift.
        """
        app = self._app
        owner_transcript = owner_names = None
        if app._owner_client is not None:
            owner_client = app._owner_client
            owner_transcript = app._transcript_builder(owner_client)
            owner_names = app._once(
                "_owner_channel_name_resolver",
                lambda: ChannelNameResolver(owner_client, app._channel_display_name),
            )
        return LinkedThreadNote(
            LinkedThreadReader(
                app._transcript_builder(),
                app._channel_names(),
                max_links=app._settings.linked_thread_max,
                owner_transcript=owner_transcript,
                owner_channel_name=owner_names,
            ),
            max_chars=app._settings.linked_thread_note_max_chars,
        )

    def channel_display_name(self, channel: str) -> str:
        app = self._app
        config = app._channels.get(channel)
        return getattr(config, "name", "") or ""

    def channel_names(self) -> ChannelNameResolver:
        app = self._app

        def build() -> ChannelNameResolver:
            return ChannelNameResolver(app._client, app._channel_display_name)

        return app._once("_channel_name_resolver", build)

    def history_port(self) -> SlackHistoryPort:
        app = self._app
        return SlackHistoryPort(
            HistoryReader(app._client, app._settings),
            app._client,
            max_pages=app._settings.history_max_pages,
        )

    def queue(self) -> SqliteJobQueue:
        app = self._app

        def build() -> SqliteJobQueue:
            return SqliteJobQueue(app._database)

        return app._once("_queue", build)

    def download(self, url: str, token: str) -> DownloadResult:
        """Matches the signature AttachmentStore expects.

        Ignores the passed-in token — HttpDownloader fetches the same value
        itself from token_provider, and not threading it through as an
        argument is one less place it could leak into a log or exception.
        """
        app = self._app
        return HttpDownloader(app._token_provider)(url)

    def channel_members(self, channel: str) -> list[str]:
        app = self._app
        members: list[str] = []
        cursor = ""
        while True:
            response = app.client.conversations_members(channel=channel, limit=200, cursor=cursor or None)
            members.extend(response.get("members", []))
            cursor = (response.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                return members

    def is_bot_user(self, user_id: str) -> bool:
        app = self._app
        # A failed lookup counts as a bot: read as a person, every failure would raise a
        # violation notice each cycle with nothing to fix.
        try:
            user = app.client.users_info(user=user_id).get("user") or {}
        except SLACK_CALL_ERRORS as exc:
            log.warning("사용자 조회 실패, 봇으로 본다 : %s : %s", user_id, exc)
            return True
        return bool(user.get("is_bot") or user.get("id") == "USLACKBOT")
