"""Assembly of the daily learning batch and its schedule."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from ...config.settings import RuntimeSettings
from ...learning.analyzer import ProposalAnalyzer, ProposalBuilder
from ...learning.apply import LearningApplier
from ...learning.batch import LearningBatch
from ...learning.gate import CarryStore, GatePolicy, LearningGate
from ...learning.progress import ProgressStore
from ...learning.proposal import ProposalStore
from ...learning.reactions import ReactionCollector
from ...learning.render import ProposalRenderer
from ...learning.schedule import DailyBatchSchedule
from ..periodic import PeriodicRunner
from ..timezones import KST

if TYPE_CHECKING:
    from ..application import Application

log = logging.getLogger(__name__)


class LearningWiring:
    def __init__(self, app: Application) -> None:
        self._app = app

    def batch(self) -> LearningBatch:
        return self._app._once("_learning_batch", self._build_batch)

    def _build_batch(self) -> LearningBatch:
        app = self._app
        paths = app._profile.paths
        archive = app.response_archive()
        analyzer = ProposalAnalyzer(
            app.engine_invoker,
            model=app._settings.learning_model or None,
            effort=app._settings.learning_effort,
            workdir=app._profile.work_root,
            bot_name=app._profile.display_name,
            audit=app.audit().record,
        )
        return LearningBatch(
            archives=archive,
            reactions=ReactionCollector(
                threads=app._history_port(),
                thread_timestamps=archive.thread_timestamps,
                channel_id_of=self.channel_id_of,
                limit=app._settings.learning_thread_reply_limit,
            ),
            builder=ProposalBuilder(analyzer),
            store=self.proposal_store(),
            progress=self.progress_store(),
            applier=LearningApplier(paths.learned, app._profile.display_name),
            renderer=ProposalRenderer(),
            notify=app._notify_admin,
            clock=lambda: datetime.now(KST),
            gate=LearningGate(self.gate_policy()),
            # Beside the progress files, not in the proposal directory:
            # ProposalStore.latest() scans that one.
            carry=CarryStore(self.progress_store().directory / "carry.json"),
        )

    def gate_policy(self) -> GatePolicy:
        """Gate thresholds; a max defer below 1 day falls back to the default,
        since rejecting it would stop the worker from starting."""
        settings = self._app._settings
        defaults = RuntimeSettings()
        max_days = settings.learning_max_defer_days
        if max_days < 1:
            log.warning(
                "learning_max_defer_days 값이 1 미만이다(%s). %s 일로 되돌린다",
                max_days, defaults.learning_max_defer_days,
            )
            max_days = defaults.learning_max_defer_days
        return GatePolicy(min_entries=settings.learning_min_entries, max_defer_days=max_days)

    def channel_id_of(self, channel_name: str) -> str | None:
        app = self._app
        for channel_id, config in app._channels.all().items():
            if config.name == channel_name:
                return channel_id
        # owner DM has no entry in the channel registry (it isn't a public
        # channel), so it's pulled from the profile instead
        if channel_name == "dm":
            return app._profile.owner_dm or None
        return None

    def day_done(self, day: str) -> bool:
        """Treats a day as done via the store's marker rather than by checking
        for a proposal file — a day where the proposal saved but applying it
        failed would otherwise never rerun.
        """
        return self.proposal_store().is_done(day)

    def progress_store(self) -> ProgressStore:
        # Its own directory: ProposalStore.latest() scans the proposal
        # directory, and a progress file there read as a proposal.
        app = self._app
        return app._once(
            "_learning_progress", lambda: ProgressStore(app._profile.paths.proposals / "progress"),
        )

    def proposal_store(self) -> ProposalStore:
        app = self._app
        return app._once("_proposals", lambda: ProposalStore(app._profile.paths.proposals))

    def run_hour(self) -> int:
        """Learning start hour; falls back to the default when configured
        out of [0, 23] — silently accepting an out-of-range value would mean
        the schedule condition never fires.
        """
        hour = self._app._settings.learning_run_hour
        if 0 <= hour <= 23:
            return hour
        fallback = RuntimeSettings().learning_run_hour
        log.warning("learning_run_hour 값이 범위 밖이다(%s). %s 시로 되돌린다", hour, fallback)
        return fallback

    def schedule(self) -> DailyBatchSchedule:
        app = self._app
        return DailyBatchSchedule(
            clock=lambda: datetime.now(KST),
            run_hour=self.run_hour(),
            is_done=app._learning_day_done,
            unsettled_days=app._learning_progress_store().unsettled_days,
            is_waiting=app._learning_progress_store().is_waiting,
        )

    def tick(self) -> None:
        app = self._app
        day = app.learning_schedule().due_day()
        if day is None:
            return
        report = app.learning_batch().run(day)
        if not report.ran:
            log.info("%s 학습 배치를 건너뛰었다 : %s", day, report.reason)
            return
        log.info("%s 학습 배치를 마쳤다. 반영 %s, 알림 %s", day, dict(report.applied), report.notified)

    def runner(self) -> PeriodicRunner:
        """Ticks frequently, but the batch itself only runs once a day —
        each tick just cheaply checks a completion marker; DailyBatchSchedule
        owns the date logic.
        """
        return PeriodicRunner(
            self._app._learning_batch_tick,
            self._app._settings.learning_batch_interval_sec,
            name="learning_batch",
        )
