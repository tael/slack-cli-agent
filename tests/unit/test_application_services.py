"""Every periodic runner Application defines must actually be started by some process."""

from __future__ import annotations

import ast
import inspect
import logging
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from test_application import FakeSlackClient, write_profile

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.application import Application
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.core.periodic import PeriodicRunner
from slack_cli_agent.core.usage_check import CommandResult


@pytest.fixture
def client() -> FakeSlackClient:
    return FakeSlackClient()


@pytest.fixture
def profile(tmp_path: Path) -> Profile:
    return write_profile(tmp_path)


@pytest.fixture
def app(profile: Profile, client: FakeSlackClient) -> Application:
    return Application(profile, client)


def runner_factory_names() -> list[str]:
    """Read `-> PeriodicRunner` method names from source, so a new runner cannot be left out of the list."""
    source = Path(inspect.getsourcefile(Application) or "").read_text(encoding="utf-8")
    tree = ast.parse(source)
    names: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or node.name != "Application":
            continue
        for item in node.body:
            if not isinstance(item, ast.FunctionDef) or item.name.startswith("_"):
                continue
            returns = item.returns
            if isinstance(returns, ast.Name) and returns.id == "PeriodicRunner":
                names.append(item.name)
    return names


RUNNER_ARGS: dict[str, Any] = {
    "job_purge_runner": lambda app: (),
    "epoch_purge_runner": lambda app: (),
    "admin_claim_purge_runner": lambda app: (),
    "admin_claim_reclaim_runner": lambda app: (),
    "watch_runner": lambda app: (),
    "state_snapshot_runner": lambda app: (),
    "roster_refresher": lambda app: (),
    "owner_only_audit_runner": lambda app: (),
    "usage_check_runner": lambda app: (),
    "attachment_cleanup_runner": lambda app: (),
    "watch_result_cleanup_runner": lambda app: (),
    "health_runner": lambda app: (lambda reason: None,),
    "catchup_retry_runner": lambda app: (app.worker(),),
    "startup_catchup_runner": lambda app: (app.worker(),),
    "connection_catchup_runner": lambda app: (app.worker(),),
    "stale_reclaim_runner": lambda app: (app.worker(),),
    "pending_report_runner": lambda app: (),
    "guard_deny_notify_runner": lambda app: (),
    "stale_review_runner": lambda app: (),
    "learning_batch_runner": lambda app: (),
    "channel_join_runner": lambda app: (),
}


class TestEveryRunnerIsStartedSomewhere:
    def test_finds_executor_factory_in_source(self) -> None:
        """An empty list would make every comparison below vacuous."""
        assert len(runner_factory_names()) >= 5

    def test_this_test_knows_the_calling_convention_of_every_factory(self, app: Application) -> None:
        """Factories needing arguments are listed here, so a new factory trips this test first."""
        unknown = [name for name in runner_factory_names() if name not in RUNNER_ARGS]
        assert unknown == [], f"호출법을 모르는 실행기 팩토리: {unknown}"

    def test_every_defined_executor_is_in_some_bundle(self, app: Application) -> None:
        bundle = (
            *app.ingress_services(lambda reason: None).runner_names,
            *app.worker_services(app.worker()).runner_names,
        )
        omission: list[str] = []
        for name in runner_factory_names():
            runner = getattr(app, name)(*RUNNER_ARGS[name](app))
            if runner.name not in bundle:
                omission.append(f"{name} (러너 이름 {runner.name})")
        assert omission == [], f"어느 프로세스에서도 안 띄우는 실행기: {omission}"


class TestBundleComposition:
    def test_intake_bundle_starts_connection_check_roster_refresh_attachment_cleanup(self, app: Application) -> None:
        assert set(app.ingress_services(lambda reason: None).runner_names) == {
            "health",
            "roster",
            "owner_only_audit",
            "usage_check",
            "attachment_cleanup",
            "pending_report",
            "guard_deny_notify",
            "stale_review",
            "channel_join",
        }

    def test_worker_bundle_starts_state_record_watch_cleanup_and_catchup(self, app: Application) -> None:
        assert set(app.worker_services(app.worker()).runner_names) == {
            "state_snapshot",
            "watch_jobs",
            "watch_result_cleanup",
            "job_purge",
            "epoch_purge",
            "admin_claim_purge",
            "admin_claim_reclaim",
            "startup_catchup",
            "connection_catchup",
            "catchup_retry",
            "pending_report",
            "learning_batch",
            "stale_reclaim",
            "welcome:retro",
            "shadow:loop",
            # Reported even when DM replies are off (dm_attempt_log default).
            "core:dm_daily_report",
        }

    def test_stalled_job_reclaim_runs_on_an_interval(self, app: Application) -> None:
        """Reclaiming once at startup leaves a dead worker's jobs unclaimed until the next restart."""
        assert "stale_reclaim" in app.worker_services(app.worker()).runner_names

    def test_reclaim_cycle_is_longer_than_the_stall_verdict_time(self, app: Application) -> None:
        """Too short and it steals jobs from a healthy worker that is one heartbeat late."""
        assert app.settings.stale_reclaim_interval_sec > app.settings.heartbeat_stale_sec

    def test_the_roster_update_exists_only_in_intake(self, app: Application) -> None:
        """Workers run several at a time, so refreshing there would write the same file concurrently."""
        assert "roster" not in app.worker_services(app.worker()).runner_names

    def test_returns_the_same_object(self, app: Application) -> None:
        """A fresh runner per call would make the started object differ from the one asked to stop."""
        bundle = app.ingress_services(lambda reason: None)
        assert (
            bundle.runners[0] is app.health_runner(lambda reason: None)
            or bundle.runners[1] is app.roster_refresher()
        )


class TestBundleActuallyStarts:
    def test_opening_with_with_runs_everything_and_stops_on_exit(self, app: Application, monkeypatch: Any) -> None:
        with app.worker_services(app.worker()) as bundle:
            runners = [runner for runner in bundle.runners if isinstance(runner, PeriodicRunner)]
            assert runners and len(runners) == len(bundle.runners)
            assert all(runner.is_running() for runner in runners)
        for runner in runners:
            runner.join(timeout=2.0)
        assert not any(runner.is_running() for runner in runners)


class TestAttachmentCleanup:
    """A single cleanup at startup leaves every attachment received afterwards on disk."""

    def test_creates_the_attachment_repository_only_once(self, app: Application) -> None:
        """Two stores would split the directory that is cleaned from the one that is written."""
        assert app.attachments() is app.attachments()

    def test_intake_uses_that_repository(self, app: Application) -> None:
        app.ingress()
        assert app.attachments() is app.ingress()._attachments

    def test_the_cleanup_executor_calls_the_repository_cleanup(self, app: Application, tmp_path: Path) -> None:
        gets_invoked: list[bool] = []

        def cleanup(now: float | None = None) -> int:
            gets_invoked.append(True)
            return 0

        app.attachments().cleanup = cleanup  # type: ignore[method-assign]
        runner = app.attachment_cleanup_runner()
        runner._task()
        assert gets_invoked == [True]

    def test_the_cleanup_count_is_logged_even_when_zero(
        self, app: Application, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Zero removed must be distinguishable from never having run."""
        app.attachments().cleanup = lambda now=None: 0  # type: ignore[method-assign]
        with caplog.at_level(logging.INFO):
            app.attachment_cleanup_runner()._task()
        assert any("첨부" in r.getMessage() for r in caplog.records)

    def test_the_cleanup_executor_is_in_the_intake_bundle(self, app: Application) -> None:
        assert "attachment_cleanup" in app.ingress_services(lambda reason: None).runner_names

    def test_watch_result_cleanup_is_in_the_worker_bundle(self, app: Application) -> None:
        """Results of failed registrations pass no completion path, so the periodic sweep is the only cleanup."""
        assert "watch_result_cleanup" in app.worker_services(app.worker()).runner_names


class TestCatchupRetries:
    """With no caller, retry_pending() never runs and requests from an empty-history window are lost."""

    def test_executor_calls_worker_retry(self, app: Application) -> None:
        from slack_cli_agent.reliability.catchup import RetryStatus

        gets_invoked: list[bool] = []
        worker = app.worker()

        def records_and_returns_empty_list() -> list[RetryStatus]:
            gets_invoked.append(True)
            return []

        worker.retry_catchup = records_and_returns_empty_list  # type: ignore[method-assign]
        app.catchup_retry_runner(worker)._task()
        assert gets_invoked == [True]

    def test_long_blocked_channel_is_notified_to_owner(self, app: Application, client: FakeSlackClient) -> None:
        """Without the alert nobody notices catchup has been stuck for hours."""
        from slack_cli_agent.reliability.catchup import RetryStatus

        worker = app.worker()
        worker.retry_catchup = lambda: [RetryStatus(channel="C9", stuck_sec=7200.0, alert=True)]  # type: ignore[method-assign]
        app.catchup_retry_runner(worker)._task()
        sent_item = [kwargs for name, kwargs in client.calls if name == "chat_postMessage"]
        assert any("C9" in str(kwargs) for kwargs in sent_item), sent_item

    def test_says_empty_list_if_empty_record_is_reason(self, app: Application, client: FakeSlackClient) -> None:
        from slack_cli_agent.reliability.catchup import RetryStatus, StuckCause

        worker = app.worker()
        worker.retry_catchup = lambda: [  # type: ignore[method-assign]
            RetryStatus(channel="C9", stuck_sec=7200.0, alert=True, cause=StuckCause.EMPTY_HISTORY)
        ]
        app.catchup_retry_runner(worker)._task()
        body = str([kwargs for name, kwargs in client.calls if name == "chat_postMessage"])
        assert "빈 목록" in body
        assert "스레드" not in body

    def test_if_the_reason_is_a_long_thread_unread_it_says_so(
        self, app: Application, client: FakeSlackClient
    ) -> None:
        """Blaming "empty history" for another cause sends the owner hunting a Slack outage that never was."""
        from slack_cli_agent.reliability.catchup import RetryStatus, StuckCause

        worker = app.worker()
        worker.retry_catchup = lambda: [  # type: ignore[method-assign]
            RetryStatus(
                channel="C9",
                stuck_sec=7200.0,
                alert=True,
                cause=StuckCause.UNREADABLE_THREAD,
                unreadable_threads=2,
            )
        ]
        app.catchup_retry_runner(worker)._task()
        body = str([kwargs for name, kwargs in client.calls if name == "chat_postMessage"])
        assert "C9" in body
        assert "긴 스레드 2개를 끝까지 읽지 못했습니다" in body
        assert "빈 목록" not in body

    def test_says_so_when_not_knowing_identity_is_the_reason(self, app: Application, client: FakeSlackClient) -> None:
        from slack_cli_agent.reliability.catchup import RetryStatus, StuckCause

        worker = app.worker()
        worker.retry_catchup = lambda: [  # type: ignore[method-assign]
            RetryStatus(channel="C9", stuck_sec=7200.0, alert=True, cause=StuckCause.UNKNOWN_IDENTITY)
        ]
        app.catchup_retry_runner(worker)._task()
        body = str([kwargs for name, kwargs in client.calls if name == "chat_postMessage"])
        assert "사용자 정보를 확인하지 못해" in body
        assert "빈 목록" not in body

    def test_if_not_blocked_it_does_not_notify(self, app: Application, client: FakeSlackClient) -> None:
        from slack_cli_agent.reliability.catchup import RetryStatus

        worker = app.worker()
        worker.retry_catchup = lambda: [RetryStatus(channel="C1", stuck_sec=1.0, alert=False)]  # type: ignore[method-assign]
        app.catchup_retry_runner(worker)._task()
        assert [name for name, _ in client.calls if name == "chat_postMessage"] == []


class TestUnsentReport:
    """A restart notice goes out while the socket is still unstable, so a failed send must be retried."""

    def test_on_send_failure_it_leaves_a_record(self, app: Application, monkeypatch: Any) -> None:
        def failure(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("슬랙에 못 닿는다")

        monkeypatch.setattr(app.publisher(), "post", failure)
        app._notify_owner("재기동 사유")
        assert "재기동 사유" in app.pending_report()._path.read_text(encoding="utf-8")

    def test_on_send_success_it_does_not_keep_it(self, app: Application) -> None:
        app._notify_owner("정상 보고")
        assert not app.pending_report()._path.exists()

    def test_executor_resends_remaining_reports(self, app: Application, client: FakeSlackClient) -> None:
        app.pending_report().save("밀린 보고")
        app.pending_report_runner()._task()
        assert not app.pending_report()._path.exists()
        assert any("밀린 보고" in str(kwargs) for name, kwargs in client.calls if name == "chat_postMessage")

    def test_executor_is_in_both_bundles(self, app: Application) -> None:
        """A report left by one process must still go out when only the other process is alive."""
        assert "pending_report" in app.ingress_services(lambda reason: None).runner_names
        assert "pending_report" in app.worker_services(app.worker()).runner_names


class Test_catchup_right_after_recovery:
    """Requests arriving while Slack was unreachable never come back as socket events."""

    @staticmethod
    def swaps_worker(app: Application, reaches: list[bool]) -> tuple[Any, list[tuple[list[str], float | None]]]:
        from slack_cli_agent.reliability.catchup import CatchupReport

        record: list[tuple[list[str], float | None]] = []
        worker = app.worker()
        worker.retry_catchup = list  # type: ignore[method-assign]

        def catches_up(channels: list[str], window_sec: float | None = None) -> CatchupReport:
            record.append((channels, window_sec))
            return CatchupReport(missed=[], skipped=[], unchecked_channels=[])

        worker.catch_up = catches_up  # type: ignore[method-assign]
        app._slack_reachable = lambda: reaches[0]  # type: ignore[method-assign]
        return worker, record

    def test_continuing_to_hit_does_not_catch_up(self, app: Application) -> None:
        worker, record = self.swaps_worker(app, [True])
        runner = app.catchup_retry_runner(worker)
        runner._task()
        runner._task()
        assert record == []

    def test_catches_up_in_the_round_that_came_back(self, app: Application) -> None:
        reaches = [True]
        worker, record = self.swaps_worker(app, reaches)
        runner = app.catchup_retry_runner(worker)
        runner._task()
        reaches[0] = False
        runner._task()
        reaches[0] = True
        runner._task()
        assert len(record) == 1

    def test_a_long_disconnected_time_widens_the_window(self, profile: Profile, client: FakeSlackClient) -> None:
        clock_time = [1000.0]
        app = Application(profile, client, clock=lambda: clock_time[0])
        reaches = [True]
        worker, record = self.swaps_worker(app, reaches)
        runner = app.catchup_retry_runner(worker)
        runner._task()
        reaches[0] = False
        runner._task()
        clock_time[0] += 20000.0
        reaches[0] = True
        runner._task()
        # Outage span plus margin exceeds the default window, so that wins.
        assert record[0][1] == 20000.0 + 600

    def test_the_window_does_not_exceed_the_max_value(self, profile: Profile, client: FakeSlackClient) -> None:
        """Widening without a cap makes one pass read days of history for the whole channel."""
        clock_time = [1000.0]
        app = Application(profile, client, clock=lambda: clock_time[0])
        reaches = [True]
        worker, record = self.swaps_worker(app, reaches)
        runner = app.catchup_retry_runner(worker)
        runner._task()
        reaches[0] = False
        runner._task()
        clock_time[0] += 10_000_000.0
        reaches[0] = True
        runner._task()
        assert record[0][1] == app.settings.catchup_max_window_sec


class TestRecoveryReport:
    """Without the notice the operator learns neither that there was an outage nor that the gap was swept."""

    @staticmethod
    def recovers(app: Application) -> list[tuple[str, dict[str, Any]]]:
        from slack_cli_agent.reliability.catchup import CatchupReport

        reaches = [True]
        worker = app.worker()
        worker.retry_catchup = list  # type: ignore[method-assign]
        worker.catch_up = lambda channels, window_sec=None: CatchupReport(  # type: ignore[method-assign]
            missed=[
                RequestContext(channel="C1", user="U1", ts="1.1", thread_ts="1.1", text="안녕"),
                RequestContext(channel="C1", user="U1", ts="1.2", thread_ts="1.2", text="또"),
            ],
            skipped=[],
            unchecked_channels=[],
        )
        app._slack_reachable = lambda: reaches[0]  # type: ignore[method-assign]
        runner = app.catchup_retry_runner(worker)
        runner._task()
        reaches[0] = False
        runner._task()
        reaches[0] = True
        runner._task()
        return app._client.calls  # type: ignore[attr-defined]

    def test_recovery_is_notified_to_owner(self, app: Application, client: FakeSlackClient) -> None:
        sent_item = [kwargs for name, kwargs in self.recovers(app) if name == "chat_postMessage"]
        assert any("연결 복구" in str(kwargs) for kwargs in sent_item), sent_item

    def test_also_reports_count_processed_by_catchup(self, app: Application, client: FakeSlackClient) -> None:
        """Without the count, a swept gap and an empty gap look the same."""
        sent_item = [kwargs for name, kwargs in self.recovers(app) if name == "chat_postMessage"]
        assert any("2건" in str(kwargs) for kwargs in sent_item), sent_item

    def test_reports_recovery_even_if_catchup_fails(self, app: Application, client: FakeSlackClient) -> None:
        """check() consumes the recovery once, so a failing catchup must not swallow the recovery notice."""
        reaches = [True]
        worker = app.worker()
        worker.retry_catchup = list  # type: ignore[method-assign]

        def catchup_raises(channels: list[str], window_sec: float | None = None) -> Any:
            raise RuntimeError("슬랙 기록 조회 실패")

        worker.catch_up = catchup_raises  # type: ignore[method-assign]
        app._slack_reachable = lambda: reaches[0]  # type: ignore[method-assign]
        runner = app.catchup_retry_runner(worker)
        runner._task()
        reaches[0] = False
        runner._task()
        reaches[0] = True
        runner._task()
        sent_item = [kwargs for name, kwargs in client.calls if name == "chat_postMessage"]
        assert any("연결 복구" in str(kwargs) for kwargs in sent_item), sent_item
        assert any("캐치업 실패" in str(kwargs) for kwargs in sent_item), sent_item

    def test_recovery_is_notified_only_once(self, app: Application, client: FakeSlackClient) -> None:
        """OutageTracker.check() reports a recovery for one pass only, so the wiring must notify once."""
        reaches = [True]
        worker, _ = Test_catchup_right_after_recovery.swaps_worker(app, reaches)
        runner = app.catchup_retry_runner(worker)
        runner._task()
        reaches[0] = False
        runner._task()
        reaches[0] = True
        runner._task()
        runner._task()
        runner._task()
        recovery_report = [
            kwargs
            for name, kwargs in client.calls
            if name == "chat_postMessage" and "연결 복구" in str(kwargs)
        ]
        assert len(recovery_report) == 1, recovery_report

    def test_mcp_server_state_reported_together(self, app: Application, client: FakeSlackClient) -> None:
        """After a sleeping laptop wakes, this report is the only place a silently dropped MCP shows up."""
        sent_item = [kwargs for name, kwargs in self.recovers(app) if name == "chat_postMessage"]
        assert any("MCP 서버" in str(kwargs) for kwargs in sent_item), sent_item

    def test_reports_mcp_server_that_cannot_start_by_name(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        profile = write_profile(
            tmp_path, mcp_servers={"없는서버": {"command": "/없는/경로/binary"}}
        )
        sent_item = [
            kwargs for name, kwargs in self.recovers(Application(profile, client))
            if name == "chat_postMessage"
        ]
        merged_item = str(sent_item)
        assert "없는서버" in merged_item, sent_item
        assert "도구가 빠진 채로" in merged_item, sent_item

    def test_does_not_notify_if_not_disconnected(self, app: Application, client: FakeSlackClient) -> None:
        worker = app.worker()
        worker.retry_catchup = list  # type: ignore[method-assign]
        app._slack_reachable = lambda: True  # type: ignore[method-assign]
        runner = app.catchup_retry_runner(worker)
        runner._task()
        runner._task()
        assert [name for name, _ in client.calls if name == "chat_postMessage"] == []

    def test_long_disconnection_is_reported_as_network_level_outage(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        """An outage longer than capture_after_sec is below the socket layer (DNS/Wi-Fi) and says so."""
        clock_time = [1000.0]
        app = Application(profile, client, clock=lambda: clock_time[0])
        reaches = [True]
        worker, _ = Test_catchup_right_after_recovery.swaps_worker(app, reaches)
        runner = app.catchup_retry_runner(worker)
        runner._task()
        reaches[0] = False
        runner._task()
        clock_time[0] += 300.0  # Past capture_after_sec, so this counts as a network-level outage.
        reaches[0] = True
        runner._task()
        merged_item = str([kwargs for name, kwargs in client.calls if name == "chat_postMessage"])
        assert "연결 복구" in merged_item
        assert "DNS" in merged_item or "Wi-Fi" in merged_item, merged_item
        assert "5분" in merged_item, merged_item

    def test_a_short_drop_is_not_treated_as_a_network_level_outage(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        """A short API blip must not be declared a DNS/Wi-Fi outage."""
        clock_time = [1000.0]
        app = Application(profile, client, clock=lambda: clock_time[0])
        reaches = [True]
        worker, _ = Test_catchup_right_after_recovery.swaps_worker(app, reaches)
        runner = app.catchup_retry_runner(worker)
        runner._task()
        reaches[0] = False
        runner._task()
        clock_time[0] += 20.0  # Below capture_after_sec.
        reaches[0] = True
        runner._task()
        merged_item = str([kwargs for name, kwargs in client.calls if name == "chat_postMessage"])
        assert "연결 복구" in merged_item
        assert "DNS" not in merged_item and "Wi-Fi" not in merged_item, merged_item


class TestReportLeftAtRecoveryIsEmittedImmediately:
    """Recovery is the moment the unstable socket clears, so a pending report must flush in that pass."""

    def test_sends_report_left_in_recovery_round(
        self, app: Application, client: FakeSlackClient
    ) -> None:
        app.pending_report().save("남겨둔_재기동_보고_XYZ")
        reaches = [True]
        worker, _ = Test_catchup_right_after_recovery.swaps_worker(app, reaches)
        runner = app.catchup_retry_runner(worker)
        runner._task()
        reaches[0] = False
        runner._task()
        reaches[0] = True
        runner._task()
        sent_item = [
            kwargs
            for name, kwargs in client.calls
            if name == "chat_postMessage" and "남겨둔_재기동_보고_XYZ" in str(kwargs)
        ]
        assert sent_item, client.calls
        assert not (app._profile.state_dir / "pending_report.json").exists()

    def test_does_not_flush_needlessly_when_not_recovery(
        self, app: Application, client: FakeSlackClient
    ) -> None:
        """A normal pass belongs to the pending_report runner; flushing every pass duplicates that duty."""
        app.pending_report().save("평상_회차_보고_ABC")
        worker = app.worker()
        worker.retry_catchup = list  # type: ignore[method-assign]
        app._slack_reachable = lambda: True  # type: ignore[method-assign]
        runner = app.catchup_retry_runner(worker)
        runner._task()
        runner._task()
        sent_item = [
            kwargs
            for name, kwargs in client.calls
            if name == "chat_postMessage" and "평상_회차_보고_ABC" in str(kwargs)
        ]
        assert sent_item == [], sent_item


class TestSlowRequestReportTranscriptReader:
    """Building ClaudeTranscriptReader unconditionally searches Claude transcript paths on a codex profile."""

    def test_claude_profile_uses_claude_reader(self, tmp_path: Path, client: FakeSlackClient) -> None:
        from slack_cli_agent.engine.transcript import ClaudeTranscriptReader

        app = Application(write_profile(tmp_path), client)
        assert isinstance(app.transcript_reader(), ClaudeTranscriptReader)

    def test_codex_profile_does_not_use_claude_reader(self, tmp_path: Path, client: FakeSlackClient) -> None:
        binary = tmp_path / "bin" / "fake-engine"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        profile = write_profile(
            tmp_path, primary_engine={"type": "codex", "binary": str(binary), "model": "model-a"}
        )
        from slack_cli_agent.engine.transcript import ClaudeTranscriptReader

        app = Application(profile, client)
        # An empty result proves nothing: the Claude reader is also empty when the file is missing.
        assert not isinstance(app.transcript_reader(), ClaudeTranscriptReader)

    def test_keeps_using_the_reader_once_built(self, app: Application) -> None:
        """Two readers would read the transcript twice."""
        assert app.transcript_reader() is app.transcript_reader()


class TestLinkedThreadChannelName:
    """Without this wiring the notice carries a raw channel ID; the component test passes either way."""

    LINK = "https://example.slack.com/archives/C0EXAMPLE01/p1788253544408049"

    def test_an_unregistered_channel_uses_the_name_looked_up_from_slack(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        client.channel_names["C0EXAMPLE01"] = "운영-공지"
        app = Application(profile, client)

        note = app._linked_threads().of(self.LINK)

        assert "운영-공지" in note
        assert "C0EXAMPLE01" not in note

    def test_a_failed_lookup_uses_the_channel_id(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        client.channel_info_error = "조회 실패"
        app = Application(profile, client)

        assert "C0EXAMPLE01" in app._linked_threads().of(self.LINK)

    def test_the_lookup_result_is_cached(self, profile: Profile, client: FakeSlackClient) -> None:
        client.channel_names["C0EXAMPLE01"] = "운영-공지"
        app = Application(profile, client)

        app._linked_threads().of(self.LINK)
        app._linked_threads().of(self.LINK)

        lookup = [call for call in client.calls if call[0] == "conversations_info"]
        assert len(lookup) == 1


class _private_blocked(FakeSlackClient):
    """Fails thread lookup the way a private channel the bot was never invited to does."""

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        self._record("conversations_replies", **kwargs)
        raise RuntimeError("channel_not_found")


class _owner_session(FakeSlackClient):
    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        self._record("conversations_replies", **kwargs)
        return {"messages": [{"ts": "1788253544.408049", "user": "U9", "text": "비공개 할증 요청"}]}


class Test_owner_session_link_read_assembly:
    """The owner client must read links on owner turns only."""

    LINK = "https://example.slack.com/archives/C0EXAMPLE01/p1788253544408049"

    def test_owner_turn_reads_with_user_session(self, profile: Profile) -> None:
        owner = _owner_session()
        app = Application(profile, _private_blocked(), owner_client=owner)
        note = app._linked_threads().of(self.LINK, as_owner=True)
        assert "비공개 할증 요청" in note
        assert any(c[0] == "conversations_replies" for c in owner.calls)

    def test_non_owner_turn_does_not_call_user_session(self, profile: Profile) -> None:
        owner = _owner_session()
        app = Application(profile, _private_blocked(), owner_client=owner)
        note = app._linked_threads().of(self.LINK)
        assert "비공개 할증 요청" not in note
        assert "읽지 못했다" in note
        assert owner.calls == []

    def test_pipeline_does_not_use_user_session_on_non_owner_turn(self, profile: Profile) -> None:
        owner = _owner_session()
        app = Application(profile, _private_blocked(), owner_client=owner)
        hook = app.pipeline()._prompt._linked_threads
        assert hook is not None
        assert "비공개 할증 요청" not in hook(self.LINK, "C099", (), False, "")
        assert owner.calls == []
        assert "비공개 할증 요청" in hook(self.LINK, "C099", (), True, "")

    def test_owner_turn_uses_only_bot_token_if_no_user_session(self, profile: Profile) -> None:
        app = Application(profile, _private_blocked())
        assert "읽지 못했다" in app._linked_threads().of(self.LINK, as_owner=True)


class TestUsageCheckRunner:
    """The command itself judges and alerts; what matters is that it is called, and not called unconfigured."""

    def test_calls_the_command_when_the_profile_has_one(
        self, tmp_path: Path, client: FakeSlackClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        profile = write_profile(tmp_path, usage_check_command=["usage.py", "--check"])
        app = Application(profile, client)
        record: list[Sequence[str]] = []

        def run(command: Sequence[str], timeout_sec: float) -> CommandResult:
            record.append(command)
            return CommandResult(returncode=0, stdout="", stderr="")

        app._usage_check_run = run

        app.usage_check_runner()._task()  # type: ignore[attr-defined]

        assert record == [("usage.py", "--check")]

    def test_without_a_command_it_calls_nothing(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        app = Application(write_profile(tmp_path), client)
        record: list[Sequence[str]] = []

        def run(command: Sequence[str], timeout_sec: float) -> CommandResult:
            record.append(command)
            return CommandResult(returncode=0, stdout="", stderr="")

        app._usage_check_run = run

        app.usage_check_runner()._task()  # type: ignore[attr-defined]

        assert record == []

    def test_first_check_runs_a_while_after_startup_not_immediately(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        """The command decides how many samples it needs, so the first run waits instead of firing at startup."""
        app = Application(write_profile(tmp_path, usage_check_command=["usage.py", "--check"]), client)

        assert app.usage_check_runner().initial_delay_sec == 60

    def test_other_periodic_executors_run_immediately_at_startup(self, app: Application) -> None:
        """The delay applies only to the runner that asked for it."""
        delayed = [
            name
            for name in runner_factory_names()
            if name != "usage_check_runner"
            and getattr(app, name)(*RUNNER_ARGS[name](app)).initial_delay_sec != 0
        ]
        assert delayed == []


class TestBundleSelfWatch:
    """A periodic runner thread can end without killing the process, so the bundle watches its threads."""

    def test_the_watch_interval_is_attached_to_the_intake_bundle(self, app: Application) -> None:
        group = app.ingress_services(lambda reason: None)

        assert group._watch_interval_sec > 0  # type: ignore[attr-defined]

    def test_also_attached_to_worker_bundle(self, app: Application) -> None:
        group = app.worker_services(app.worker())

        assert group._watch_interval_sec > 0  # type: ignore[attr-defined]

    def test_notification_path_attached_when_owner_exists(self, app: Application) -> None:
        group = app.ingress_services(lambda reason: None)

        assert group._notify is not None  # type: ignore[attr-defined]


class TestFinishedConnectionGenerationCleanup:
    """No caller for purge_done let the ledger grow without bound."""

    def test_called_after_retention_has_passed(self, app: Application) -> None:
        invoked_value: list[float] = []

        def record(older_than: float) -> int:
            invoked_value.append(older_than)
            return 0

        app.connection_epochs().purge_done = record  # type: ignore[method-assign]
        app._purge_done_epochs()
        assert invoked_value
        expected = time.time() - app._settings.epoch_retention_sec
        assert abs(invoked_value[0] - expected) < 5

    def test_retention_is_longer_than_catchup_grace(self, app: Application) -> None:
        """Purging a generation too early destroys the evidence for sweeping that gap."""
        assert app._settings.epoch_retention_sec > app._settings.catchup_grace_sec


class TestOwnerOnlyCheckActuallyQueries:
    """Checking the wiring alone misses whether client is a property: it ended every pass with
    'WebClient' object is not callable."""

    def test_the_member_lookup_goes_out_to_slack(self, tmp_path: Path, client: FakeSlackClient) -> None:
        profile = write_profile(tmp_path, settings={"owner_only_channels": ["C1"]})
        app = Application(profile, client)
        app.owner_only_audit_runner()._task()
        assert [name for name, _ in client.calls if name == "conversations_members"]

    def test_bot_verdict_goes_out_to_slack(self, tmp_path: Path, client: FakeSlackClient) -> None:
        app = Application(write_profile(tmp_path), client)
        app._is_bot_user("U1")
        assert [name for name, _ in client.calls if name == "users_info"]


class TestIntakeLockBudget:
    """Having the component is not the same as having it wired."""

    def test_the_lock_budget_is_wired_into_intake(self, app: Application) -> None:
        assert app.ingress()._lock_budget is not None

    def test_db_lock_standby_gets_shorter_within_budget(self, app: Application) -> None:
        budget = app.ingress()._lock_budget
        assert budget is not None
        database = app.database
        default = int(database.connect().execute("PRAGMA busy_timeout").fetchone()[0])
        with budget():
            busy_timeout_ms = int(database.connect().execute("PRAGMA busy_timeout").fetchone()[0])
        assert default == 30_000
        assert busy_timeout_ms == int(app._settings.ingress_lock_budget_sec * 1000)

    def test_budget_sum_is_shorter_than_slack_ack_limit(self, app: Application) -> None:
        """A fully blocked pool delays the callback of every event behind it."""
        settings = app._settings
        ingress = app.ingress()
        attempt = ingress._enqueue_attempts
        lock_access_count = attempt + 1  # enqueue attempts plus the blocked_on_thread check
        standby = settings.ingress_lock_budget_sec * lock_access_count
        backoff = sum(ingress._enqueue_retry_wait_sec * (n + 1) for n in range(attempt - 1))
        upper_bound = standby + backoff
        assert upper_bound <= 1.5, f"접수 경로 상한이 {upper_bound:.2f}초다"


class TestOwnerSessionSettingMissing:
    """A credentials file with no user_token left the owner session off, and nothing in the log said so."""

    def test_warns_when_owner_exists_but_user_token_missing(
        self, profile: Profile, caplog: pytest.LogCaptureFixture
    ) -> None:
        from slack_cli_agent.slack.credentials import CredentialResolver

        resolver = CredentialResolver(
            default_path=profile.paths.root / "없는파일.json", configured_path=None, env={}
        )
        with caplog.at_level(logging.WARNING):
            app = Application.from_profile(profile, client=FakeSlackClient(), resolver=resolver)
        assert app._owner_client is None
        assert any("user_token" in r.getMessage() for r in caplog.records)

    def test_xoxc_token_without_a_cookie_does_not_create_an_owner_session(
        self, profile: Profile, caplog: pytest.LogCaptureFixture
    ) -> None:
        from slack_cli_agent.slack.credentials import CredentialResolver

        resolver = CredentialResolver(
            default_path=profile.paths.root / "없는파일.json", configured_path=None,
            env={"SLACK_USER_TOKEN": "xoxc-1"},
        )
        with caplog.at_level(logging.WARNING):
            app = Application.from_profile(profile, client=FakeSlackClient(), resolver=resolver)
        assert app._owner_client is None
        assert any("user_cookie" in r.getMessage() for r in caplog.records)

    def test_only_owner_turn_reads_private_link_with_token_and_cookie_of_credential_file(
        self, profile: Profile, tmp_path: Path
    ) -> None:
        import json as _json
        import os as _os

        from slack_cli_agent.slack.credentials import CredentialResolver

        path = tmp_path / "credentials.json"
        path.write_text(_json.dumps({
            "bot_token": "xoxb-1", "user_token": "xoxc-1", "user_cookie": "xoxd-2",
        }))
        _os.chmod(path, 0o600)
        resolver = CredentialResolver(default_path=path, configured_path=None, env={})
        app = Application.from_profile(profile, client=_private_blocked(), resolver=resolver)
        owner = app._owner_client
        assert owner is not None
        assert owner.token == "xoxc-1"
        assert owner.headers["Cookie"] == "d=xoxd-2"
        app._owner_client = _owner_session()
        hook = app.pipeline()._prompt._linked_threads
        assert hook is not None
        assert "비공개 할증 요청" not in hook(Test_owner_session_link_read_assembly.LINK, "C099", (), False, "")
        assert app._owner_client.calls == []
        assert "비공개 할증 요청" in hook(Test_owner_session_link_read_assembly.LINK, "C099", (), True, "")
