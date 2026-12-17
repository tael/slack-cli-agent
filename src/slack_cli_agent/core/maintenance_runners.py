"""Periodic retention sweeps and stale-claim reclaim, split out of Application."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from .periodic import PeriodicRunner

if TYPE_CHECKING:
    from ..config.settings import RuntimeSettings
    from ..jobs.queue import SqliteJobQueue
    from ..slack.reactions import ReactionMarker
    from ..storage.admin_claims import AdminClaims
    from ..storage.connection_epochs import SqliteConnectionEpochs
    from .sweeplog import SweepLog
    from .worker import Worker

log = logging.getLogger("slack_cli_agent.core.application")


class MaintenanceRunners:
    """Mixin for Application: the runners that purge finished rows and reclaim stale work."""

    if TYPE_CHECKING:
        _settings: RuntimeSettings
        _job_purge_log: SweepLog
        _admin_claim_purge_log: SweepLog
        _epoch_purge_log: SweepLog

        def queue(self) -> SqliteJobQueue: ...

        def admin_claims(self) -> AdminClaims: ...

        def connection_epochs(self) -> SqliteConnectionEpochs: ...

        def reactions(self) -> ReactionMarker: ...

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
        return PeriodicRunner(self._purge_finished_jobs, self._settings.job_purge_interval_sec, name="job_purge")

    def _purge_finished_jobs(self) -> None:
        removed = self.queue().purge_finished(time.time() - self._settings.job_retention_sec)
        self._job_purge_log.record(removed)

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
        stale = self.admin_claims().reclaim_stale(time.time() - self._settings.admin_claim_stale_sec)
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
        removed = self.connection_epochs().purge_done(time.time() - self._settings.epoch_retention_sec)
        self._epoch_purge_log.record(removed)
