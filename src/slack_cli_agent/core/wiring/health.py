"""Assembly of the health, roster, connection and attachment housekeeping components."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from ...observability.app_snapshot import ApplicationSnapshotSource
from ...observability.state_snapshot import StateSnapshotBuilder, StateSnapshotWriter
from ...reliability.channel_join import join_registered_channels
from ...reliability.health import HealthMonitor, SelfRestarter, SocketErrorWatch
from ...reliability.startup import StartupCatchup
from ...slack.attachments import AttachmentStore
from ...slack.owner_only_audit import OwnerOnlyChannelAudit
from ...slack.roster import RosterBuilder
from ...storage.connection_epochs import SqliteConnectionEpochs
from ..periodic import PeriodicRunner
from ..usage_check import UsageCheck

if TYPE_CHECKING:
    from ..application import Application

log = logging.getLogger("slack_cli_agent.core.application")


# Loggers whose socket-connection warnings the connection watch attaches to.
SOCKET_LOGGERS: tuple[str, ...] = ("slack_sdk.socket_mode", "slack_bolt")
# Delays the first usage check so one sample is stored before any judgement.
USAGE_CHECK_FIRST_DELAY_SEC = 60.0


class HealthWiring:
    def __init__(self, app: Application) -> None:
        self._app = app

    def roster_builder(self) -> RosterBuilder:
        """Not built in __init__ — that would make assembly itself require a
        Slack call, tying pre-startup checks to the network. Cached so the
        periodic refresher and direct calls write through the same instance.
        """
        app = self._app

        def build() -> RosterBuilder:
            return RosterBuilder(
                app._client,
                app._profile.roster_file,
                handle_pattern=app._settings.roster_handle_pattern,
            )

        return app._once("_roster_builder", build)

    def roster_refresher(self) -> PeriodicRunner:
        """Doesn't start itself. Ingress and worker processes assemble the
        same Application, and if both refreshed the roster they'd write the
        same file concurrently — which process owns it is that process's
        call, not assembly's. Cached so the instance that gets started is
        the one that gets stopped, or stop() would leave an earlier thread running.
        """
        app = self._app

        def build() -> PeriodicRunner:
            return PeriodicRunner(
                app.roster_builder().refresh,
                app._settings.roster_refresh_sec,
                name="roster",
            )

        return app._once("_roster_refresher", build)

    def owner_only_audit_runner(self) -> PeriodicRunner:
        """Checks that owner-only declarations still match real members. Ingress only:
        several workers would send the same warning repeatedly.
        """
        app = self._app
        audit = OwnerOnlyChannelAudit(
            channels=sorted(app._settings.owner_only_channels),
            owner_user_id=app._profile.owner_user_id,
            # Controllers hold the same top-level rights as the owner, and co-owners
            # are members of an owner-only channel in their own right, so both are
            # passed in and not flagged as outsiders.
            controller_user_ids=(
                *app._profile.controller_user_ids,
                *app._profile.co_owner_user_ids,
            ),
            list_members=app._channel_members,
            # Slack's member list gives bots as user IDs too; only users.info's is_bot
            # tells a person from a bot.
            is_bot=app._is_bot_user,
            notify=app._notify_owner if app._profile.owner_user_id else None,
            user_name=app._names.resolve,
            channel_name=app._channel_names().resolve,
        )
        return PeriodicRunner(
            audit.check,
            app._settings.owner_only_audit_interval_sec,
            name="owner_only_audit",
        )

    def usage_check_runner(self) -> PeriodicRunner:
        """Runs the operator-registered usage check command periodically. Ingress only:
        running it per worker would repeat the same notice.
        """
        app = self._app
        check = UsageCheck(
            app._profile.usage_check_command,
            app._usage_check_run,
            timeout_sec=app._settings.usage_check_timeout_sec,
        )
        return PeriodicRunner(
            check.check_once,
            app._settings.usage_check_interval_sec,
            name="usage_check",
            initial_delay_sec=USAGE_CHECK_FIRST_DELAY_SEC,
        )

    def connection_watch(self) -> SocketErrorWatch:
        """SocketErrorWatch is a logging.Handler; attaching it to loggers is
        assembly's job, not the watch's own — without this, socket drops go
        uncounted, and a dormant watch looks identical to no watch at all.

        Attaches to both slack_sdk and slack_bolt loggers since SlackGateway
        takes an injected connector and could be wired to either.
        """
        app = self._app

        def build() -> SocketErrorWatch:
            watch = SocketErrorWatch()
            for name in SOCKET_LOGGERS:
                logging.getLogger(name).addHandler(watch)
            return watch

        return app._once("_connection_watch", build)

    def health_monitor(self, restart: Callable[[str], None]) -> HealthMonitor:
        app = self._app
        # restart isn't performed here — killing the process is a real side
        # effect, so only the reason is handed to the restart callback
        return HealthMonitor(
            watch=app.connection_watch(),
            reachable=app._slack_reachable,
            restart=restart,
            settings=app._settings,
        )

    def health_runner(self, restart: Callable[[str], None]) -> PeriodicRunner:
        """Without this runner, socket errors could pile up forever without
        ever triggering a restart. The monitor is cached, not rebuilt per
        tick, because it tracks its down-since timestamp internally —
        recreating it would make a recovered connection look like it never went down.
        """
        app = self._app

        def build() -> PeriodicRunner:
            monitor = app.health_monitor(restart)
            return PeriodicRunner(
                monitor.check,
                app._settings.health_interval_sec,
                name="health",
            )

        return app._once("_health_runner", build)

    def attachments(self) -> AttachmentStore:
        app = self._app

        # cached so ingress and the cleanup runner share the same store —
        # otherwise they could point at different directories, and an
        # anonymous instance would give cleanup nothing to reference
        def build() -> AttachmentStore:
            return AttachmentStore(
                attach_dir=app._profile.attach_dir,
                token_provider=app._token_provider,
                downloader=app._download,
            )

        return app._once("_attachments", build)

    def attachment_cleanup_runner(self) -> PeriodicRunner:
        app = self._app
        # without this, downloaded attachments accumulate forever
        return PeriodicRunner(
            app._cleanup_attachments,
            app._settings.attachment_cleanup_interval_sec,
            name="attachment_cleanup",
        )

    def cleanup_attachments(self) -> None:
        app = self._app
        app._attachment_log.record(app.attachments().cleanup())

    def connection_epochs(self) -> SqliteConnectionEpochs:
        """One ledger per process: the liveness-write interval is instance
        state, so extra instances would multiply the writes."""
        app = self._app

        def build() -> SqliteConnectionEpochs:
            # Wall clock on purpose: this ledger is read by another process,
            # and app._clock is monotonic, whose origin differs per process.
            return SqliteConnectionEpochs(app._database)

        return app._once("_connection_epochs", build)

    def channel_join_runner(self) -> PeriodicRunner:
        """Joins the `"join": true` channels once at start.

        Pinned to the ingress, which runs once, so several workers don't each
        call conversations.join. The interval only spaces the one pass from
        the no-op ticks after it.
        """
        app = self._app
        once = StartupCatchup(
            lambda: join_registered_channels(app._client, app._channels, audit=app.audit().record),
            passes=1,
        )
        return PeriodicRunner(once.tick, 3600.0, name="channel_join")

    def snapshot_source(self) -> ApplicationSnapshotSource:
        app = self._app
        return ApplicationSnapshotSource(
            inflight=app.inflight,
            active=app.active_inflight,
            queue=app.queue(),
            # The snapshot is written by the worker, which has no socket. Its
            # own log watch would count zero forever and that reads as "no
            # errors". Reconnects come from the ledger ingress writes.
            socket_watch=None,
            connection_epochs=app.connection_epochs(),
            watch_jobs=app.watch_jobs(),
            is_shutting_down=lambda: app._shutting_down,
            started_at=app._started_at,
        )

    def state_snapshot_writer(self) -> StateSnapshotWriter:
        app = self._app
        return StateSnapshotWriter(
            app._profile.paths.state_snapshot,
            StateSnapshotBuilder(app._snapshot_source()),
        )

    def state_snapshot_runner(self) -> PeriodicRunner:
        app = self._app
        # shares the health-check interval; writing more often wouldn't help
        # since nothing reads the snapshot that fast
        return PeriodicRunner(
            app.state_snapshot_writer().write,
            app._settings.health_interval_sec,
            name="state_snapshot",
        )

    def self_restarter(self, exit_process: Callable[[int], None] | None = None) -> SelfRestarter:
        app = self._app
        # only notifies when an owner is configured — otherwise there's
        # nowhere to send it, so the reason just goes to the log
        return SelfRestarter(
            notify=app._notify_owner if app._profile.owner_user_id else None,
            inflight_count=lambda: app.inflight.count,
            grace_sec=app._settings.shutdown_grace_sec,
            exit_process=exit_process,
            on_shutdown_start=app.mark_shutting_down,
        )

    def slack_reachable(self) -> bool:
        app = self._app
        try:
            app._client.auth_test()
            return True
        except Exception:  # noqa: BLE001 — any exception here means unreachable, by design
            return False
