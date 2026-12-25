"""Assembly of catch-up: the startup sweep, reconnect and outage recovery, and
the retry of channels that could not be swept."""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import TYPE_CHECKING

from ...engine.mcp_health import broken_mcp_servers
from ...guard.finish_env_diff import alert_loosened
from ...reliability.catchup import CatchupService, RetryStatus, StuckCause
from ...reliability.connection import ConnectionCatchupCoordinator
from ...reliability.outage import OutageTracker
from ...reliability.pending_report import assemble_recovery_report
from ...reliability.pending_store import SqlitePendingChannelStore
from ...reliability.startup import StartupCatchup
from ...slack.gate import ResponseGate
from ..periodic import PeriodicRunner
from ..timezones import KST

if TYPE_CHECKING:
    from ..application import Application
    from ..worker import Worker

log = logging.getLogger(__name__)


def stuck_cause_text(status: RetryStatus) -> str:
    """Explains, per cause, why catch-up for a channel can't finish.

    An unreadable long thread keeps a channel on the retry list too, so
    blaming an empty channel history would send the owner looking for a
    Slack outage that isn't there.
    """
    if status.cause == StuckCause.UNREADABLE_THREAD:
        return (
            f"긴 스레드 {status.unreadable_threads}개를 끝까지 읽지 못했습니다.\n"
            "중간 페이지를 읽다 실패했거나 읽을 수 있는 페이지 수 한도를 넘었습니다.\n"
            "그 스레드에서 답을 기다리는 요청이 있어도 잡히지 않습니다.\n"
            "끝까지 읽은 나머지 스레드는 이번 점검에 반영했습니다."
        )
    if status.cause == StuckCause.UNKNOWN_IDENTITY:
        return (
            "봇 자신의 사용자 정보를 확인하지 못해 부름 여부를 판정하지 못합니다.\n"
            "그 채널에서 답을 기다리는 요청이 있어도 잡히지 않습니다."
        )
    return (
        "슬랙이 채널 기록을 계속 빈 목록으로 돌려줍니다.\n"
        "그 채널에서 답을 기다리는 요청이 있어도 잡히지 않습니다."
    )


class CatchupWiring:
    def __init__(self, app: Application) -> None:
        self._app = app

    def service(self) -> CatchupService:
        return self._app._once("_catchup_service", self._build_service)

    def _build_service(self) -> CatchupService:
        app = self._app
        return CatchupService(
            history=app._history_port(),
            gate=ResponseGate(),
            notices=app._notices,
            settings=app._settings,
            identity=app.identity,
            owner_user_id=app._profile.owner_user_id or "",
            attachments=app.attachments(),
            is_bot=app._bot_users.is_bot,
            bot_user_of=app._bot_users.user_of_bot,
            peer_limiter=app._peer_exchange,
            pending_store=SqlitePendingChannelStore(app._database),
        )

    def retry_runner(self, worker: Worker) -> PeriodicRunner:
        # Slack returning an empty channel history is usually transient —
        # without a retry, requests from that window never get picked up by any path
        app = self._app
        return PeriodicRunner(
            lambda: app._catchup_retry_tick(worker),
            app._settings.catchup_retry_interval_sec,
            name="catchup_retry",
        )

    def connection_coordinator(self, worker: Worker) -> ConnectionCatchupCoordinator:
        app = self._app
        return ConnectionCatchupCoordinator(
            store=app.connection_epochs(),
            catch_up=lambda window: self.connection_catchup(worker, window),
            settings=app._settings,
            owner=worker.worker_id,
        )

    def connection_runner(self, worker: Worker) -> PeriodicRunner:
        """Makes a socket reconnect trigger catch-up.

        The OutageTracker behind catchup_retry_runner only sees Web API
        reachability from this process, which stays fine while the ingress
        socket is down.
        """
        app = self._app
        return PeriodicRunner(
            app.connection_catchup_coordinator(worker).tick,
            app._settings.connection_catchup_interval_sec,
            name="connection_catchup",
        )

    def connection_catchup(self, worker: Worker, window: float) -> None:
        report = worker.catch_up(self._app.channel_ids(), window_sec=window)
        log.info("소켓 재연결 캐치업: 다시 처리한 요청 %d건", len(report.missed))

    def startup_runner(self, worker: Worker) -> PeriodicRunner:
        """Sweeps once at start and once more after the freshness grace period.

        The interval is that grace plus a margin, so the second pass sees the
        mentions the first one skipped for being too recent.

        The first pass runs as soon as the runner starts, on its own thread.
        This is the only startup sweep: sweeping before the worker's claim
        loop instead would hold the first claim back.
        """
        catchup = StartupCatchup(lambda: self.startup_tick(worker))
        alert = StartupCatchup(self.alert_loosened_env, passes=1)

        def tick() -> None:
            alert.tick()
            catchup.tick()

        return PeriodicRunner(
            tick,
            self._app._settings.catchup_grace_sec + 5,
            name="startup_catchup",
            initial_delay_sec=0.0,
        )

    def alert_loosened_env(self) -> None:
        app = self._app
        if app._profile.owner_user_id:
            alert_loosened(os.environ, app._notify_owner)

    def startup_tick(self, worker: Worker) -> None:
        report = worker.catch_up(self._app.channel_ids())
        log.info("기동 캐치업: 다시 처리한 요청 %d건", len(report.missed))

    def outage_tracker(self) -> OutageTracker:
        # cached — recreating it each tick would lose the previous result
        # needed to detect a recovery
        app = self._app
        return app._once(
            "_outage_tracker", lambda: OutageTracker(reachable=app._slack_reachable, now=app._clock),
        )

    def recovery_window_sec(self, outage_sec: float) -> float:
        """Widens the catch-up window to cover the outage, plus a margin for
        detection lag. Capped so one pass can't end up re-reading days of
        channel history.
        """
        settings = self._app._settings
        return min(
            max(settings.catchup_window_sec, outage_sec + 600),
            settings.catchup_max_window_sec,
        )

    def report_recovery(
        self,
        outage_sec: float,
        recovered: int,
        *,
        catchup_failed: bool = False,
        network_outage_sec: float | None = None,
    ) -> None:
        # reports the recovered count explicitly — otherwise zero recovered
        # messages would look the same as catch-up never having run
        app = self._app
        broken = broken_mcp_servers(app._profile.mcp_servers)
        lines = [
            "*연결 복구*",
            "",
            f"- 끊긴 시간 : {outage_sec / 60:.0f}분",
            f"- 복구 시각 : {datetime.now(KST).strftime('%m-%d %H:%M:%S')} KST",
        ]
        if catchup_failed:
            # Zero recovered and "catch-up itself failed" are different states; shown
            # as the former, an operator reads the gap as swept.
            lines.append("- 캐치업 실패 : 끊긴 구간의 요청을 회수하지 못했습니다")
        else:
            lines.append(f"- 캐치업으로 처리한 요청 : {recovered}건")
        lines.append(
            f"- MCP 서버 : {'전부 정상' if not broken else f'{len(broken)}개 이상 기동 실패'}"
        )
        if broken:
            lines += ["", "*기동하지 못하는 MCP 서버*"]
            lines += [f"- {name}" for name in broken]
            lines += ["", "도구가 빠진 채로 답하게 됩니다. 확인이 필요합니다."]
        if network_outage_sec is not None:
            # A sustained outage below the socket (DNS/Wi-Fi) is a different fault from
            # a Slack API blip: the process is alive while name resolution or routing
            # is gone, so the fact and its duration are reported on their own line.
            lines += [
                "",
                assemble_recovery_report(
                    reason="소켓 아래 계층(DNS/Wi-Fi)까지 닿지 않는 네트워크 수준 장애로 보입니다. "
                    "이름해석·경로를 확인해 주세요.",
                    now=app._clock(),
                    network_outage_sec=network_outage_sec,
                ),
            ]
        app._notify_owner("\n".join(lines))

    def retry_tick(self, worker: Worker) -> None:
        app = self._app
        outage_sec = app.outage_tracker().check()
        if outage_sec is not None:
            # A report left unsent during a restart is most often the restart
            # announcement itself, which failed because the socket was unstable
            # -- exactly the instability this recovery resolves. Flush it now, in the
            # same tick, instead of leaving it for the independent pending_report
            # runner, which would hold it for up to its own interval.
            app.pending_report().flush()
            # events during the outage never re-arrive via the socket, so we
            # must catch up now or lose them permanently
            log.info("슬랙 연결이 돌아왔다. 끊긴 시간 %.0f초", outage_sec)
            # check() already flipped the tracker back to healthy, so this
            # recovery can never be re-detected. The owner notification must
            # go out even if catch-up throws — otherwise a catch_up exception
            # swallows the only signal that the outage happened at all.
            # An outage that outlasts capture_after_sec is past a transient API blip
            # and most likely network-level (DNS/Wi-Fi). Flag it so the recovery report
            # names that layer; a short blip stays a plain reconnect.
            network_outage_sec = (
                outage_sec
                if app._network_escalation.needs_capture(
                    elapsed_sec=outage_sec, already_captured=False
                )
                else None
            )
            try:
                report = worker.catch_up(
                    app.channel_ids(), window_sec=self.recovery_window_sec(outage_sec)
                )
            except Exception:
                log.exception("복구 캐치업 실패")
                self.report_recovery(
                    outage_sec, 0, catchup_failed=True, network_outage_sec=network_outage_sec
                )
            else:
                self.report_recovery(
                    outage_sec, len(report.missed), network_outage_sec=network_outage_sec
                )

        for status in worker.retry_catchup():
            if not status.alert:
                continue
            # silently retrying forever would hide a channel stuck for hours from anyone
            app._notify_owner(
                "*캐치업을 오래 마치지 못하고 있습니다*\n\n"
                f"- 채널 : {status.channel}\n"
                f"- {status.stuck_sec / 60:.0f}분째입니다\n\n"
                f"{stuck_cause_text(status)}"
            )
