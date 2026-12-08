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
    "health_runner": lambda app: (lambda 사유: None,),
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


class Test모든실행기가어딘가에서기동된다:
    def test_소스에서_실행기_팩토리를_찾는다(self) -> None:
        """An empty list would make every comparison below vacuous."""
        assert len(runner_factory_names()) >= 5

    def test_모든_팩토리의_호출법을_이_시험이_안다(self, app: Application) -> None:
        """Factories needing arguments are listed here, so a new factory trips this test first."""
        미상 = [이름 for 이름 in runner_factory_names() if 이름 not in RUNNER_ARGS]
        assert 미상 == [], f"호출법을 모르는 실행기 팩토리: {미상}"

    def test_정의된_실행기가_전부_어느_묶음엔가_들어_있다(self, app: Application) -> None:
        묶음 = (
            *app.ingress_services(lambda 사유: None).runner_names,
            *app.worker_services(app.worker()).runner_names,
        )
        누락: list[str] = []
        for 이름 in runner_factory_names():
            러너 = getattr(app, 이름)(*RUNNER_ARGS[이름](app))
            if 러너.name not in 묶음:
                누락.append(f"{이름} (러너 이름 {러너.name})")
        assert 누락 == [], f"어느 프로세스에서도 안 띄우는 실행기: {누락}"


class Test묶음구성:
    def test_접수_묶음은_연결점검과_명부갱신과_첨부정리를_띄운다(self, app: Application) -> None:
        assert set(app.ingress_services(lambda 사유: None).runner_names) == {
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

    def test_워커_묶음은_상태기록과_감시와_정리와_캐치업을_띄운다(self, app: Application) -> None:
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

    def test_정체_작업_회수는_주기로_돈다(self, app: Application) -> None:
        """Reclaiming once at startup leaves a dead worker's jobs unclaimed until the next restart."""
        assert "stale_reclaim" in app.worker_services(app.worker()).runner_names

    def test_회수_주기는_정체_판정_시간보다_길다(self, app: Application) -> None:
        """Too short and it steals jobs from a healthy worker that is one heartbeat late."""
        assert app.settings.stale_reclaim_interval_sec > app.settings.heartbeat_stale_sec

    def test_명부_갱신은_접수에만_있다(self, app: Application) -> None:
        """Workers run several at a time, so refreshing there would write the same file concurrently."""
        assert "roster" not in app.worker_services(app.worker()).runner_names

    def test_같은_객체를_돌려준다(self, app: Application) -> None:
        """A fresh runner per call would make the started object differ from the one asked to stop."""
        묶음 = app.ingress_services(lambda 사유: None)
        assert 묶음.runners[0] is app.health_runner(lambda 사유: None) or 묶음.runners[1] is app.roster_refresher()


class Test묶음이실제로기동한다:
    def test_with_로_열면_전부_돌고_나오면_멈춘다(self, app: Application, monkeypatch: Any) -> None:
        with app.worker_services(app.worker()) as 묶음:
            러너들 = [러너 for 러너 in 묶음.runners if isinstance(러너, PeriodicRunner)]
            assert 러너들 and len(러너들) == len(묶음.runners)
            assert all(러너.is_running() for 러너 in 러너들)
        for 러너 in 러너들:
            러너.join(timeout=2.0)
        assert not any(러너.is_running() for 러너 in 러너들)


class Test첨부정리:
    """A single cleanup at startup leaves every attachment received afterwards on disk."""

    def test_첨부_저장소를_한_번만_만든다(self, app: Application) -> None:
        """Two stores would split the directory that is cleaned from the one that is written."""
        assert app.attachments() is app.attachments()

    def test_접수가_그_저장소를_쓴다(self, app: Application) -> None:
        app.ingress()
        assert app.attachments() is app.ingress()._attachments

    def test_정리_실행기가_저장소의_정리를_부른다(self, app: Application, tmp_path: Path) -> None:
        불린다: list[bool] = []

        def 정리(now: float | None = None) -> int:
            불린다.append(True)
            return 0

        app.attachments().cleanup = 정리  # type: ignore[method-assign]
        러너 = app.attachment_cleanup_runner()
        러너._task()
        assert 불린다 == [True]

    def test_정리_건수가_0이어도_로그에_남는다(
        self, app: Application, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Zero removed must be distinguishable from never having run."""
        app.attachments().cleanup = lambda now=None: 0  # type: ignore[method-assign]
        with caplog.at_level(logging.INFO):
            app.attachment_cleanup_runner()._task()
        assert any("첨부" in r.getMessage() for r in caplog.records)

    def test_정리_실행기가_접수_묶음에_들어_있다(self, app: Application) -> None:
        assert "attachment_cleanup" in app.ingress_services(lambda 사유: None).runner_names

    def test_감시_결과_정리가_워커_묶음에_들어_있다(self, app: Application) -> None:
        """Results of failed registrations pass no completion path, so the periodic sweep is the only cleanup."""
        assert "watch_result_cleanup" in app.worker_services(app.worker()).runner_names


class Test캐치업재시도:
    """With no caller, retry_pending() never runs and requests from an empty-history window are lost."""

    def test_실행기가_워커의_재시도를_부른다(self, app: Application) -> None:
        from slack_cli_agent.reliability.catchup import RetryStatus

        불린다: list[bool] = []
        워커 = app.worker()

        def 기록하고_빈_목록을_낸다() -> list[RetryStatus]:
            불린다.append(True)
            return []

        워커.retry_catchup = 기록하고_빈_목록을_낸다  # type: ignore[method-assign]
        app.catchup_retry_runner(워커)._task()
        assert 불린다 == [True]

    def test_오래_막힌_채널은_소유자에게_알린다(self, app: Application, client: FakeSlackClient) -> None:
        """Without the alert nobody notices catchup has been stuck for hours."""
        from slack_cli_agent.reliability.catchup import RetryStatus

        워커 = app.worker()
        워커.retry_catchup = lambda: [RetryStatus(channel="C9", stuck_sec=7200.0, alert=True)]  # type: ignore[method-assign]
        app.catchup_retry_runner(워커)._task()
        보낸것 = [kwargs for 이름, kwargs in client.calls if 이름 == "chat_postMessage"]
        assert any("C9" in str(kwargs) for kwargs in 보낸것), 보낸것

    def test_빈_기록이_사유면_빈_목록이라고_알린다(self, app: Application, client: FakeSlackClient) -> None:
        from slack_cli_agent.reliability.catchup import RetryStatus, StuckCause

        워커 = app.worker()
        워커.retry_catchup = lambda: [  # type: ignore[method-assign]
            RetryStatus(channel="C9", stuck_sec=7200.0, alert=True, cause=StuckCause.EMPTY_HISTORY)
        ]
        app.catchup_retry_runner(워커)._task()
        본문 = str([kwargs for 이름, kwargs in client.calls if 이름 == "chat_postMessage"])
        assert "빈 목록" in 본문
        assert "스레드" not in 본문

    def test_긴_스레드를_못_읽은_것이_사유면_그렇게_알린다(
        self, app: Application, client: FakeSlackClient
    ) -> None:
        """Blaming "empty history" for another cause sends the owner hunting a Slack outage that never was."""
        from slack_cli_agent.reliability.catchup import RetryStatus, StuckCause

        워커 = app.worker()
        워커.retry_catchup = lambda: [  # type: ignore[method-assign]
            RetryStatus(
                channel="C9",
                stuck_sec=7200.0,
                alert=True,
                cause=StuckCause.UNREADABLE_THREAD,
                unreadable_threads=2,
            )
        ]
        app.catchup_retry_runner(워커)._task()
        본문 = str([kwargs for 이름, kwargs in client.calls if 이름 == "chat_postMessage"])
        assert "C9" in 본문
        assert "긴 스레드 2개를 끝까지 읽지 못했습니다" in 본문
        assert "빈 목록" not in 본문

    def test_신원을_모르는_것이_사유면_그렇게_알린다(self, app: Application, client: FakeSlackClient) -> None:
        from slack_cli_agent.reliability.catchup import RetryStatus, StuckCause

        워커 = app.worker()
        워커.retry_catchup = lambda: [  # type: ignore[method-assign]
            RetryStatus(channel="C9", stuck_sec=7200.0, alert=True, cause=StuckCause.UNKNOWN_IDENTITY)
        ]
        app.catchup_retry_runner(워커)._task()
        본문 = str([kwargs for 이름, kwargs in client.calls if 이름 == "chat_postMessage"])
        assert "사용자 정보를 확인하지 못해" in 본문
        assert "빈 목록" not in 본문

    def test_막히지_않았으면_안_알린다(self, app: Application, client: FakeSlackClient) -> None:
        from slack_cli_agent.reliability.catchup import RetryStatus

        워커 = app.worker()
        워커.retry_catchup = lambda: [RetryStatus(channel="C1", stuck_sec=1.0, alert=False)]  # type: ignore[method-assign]
        app.catchup_retry_runner(워커)._task()
        assert [이름 for 이름, _ in client.calls if 이름 == "chat_postMessage"] == []


class Test보내지못한보고:
    """A restart notice goes out while the socket is still unstable, so a failed send must be retried."""

    def test_발송이_실패하면_남긴다(self, app: Application, monkeypatch: Any) -> None:
        def 실패(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("슬랙에 못 닿는다")

        monkeypatch.setattr(app.publisher(), "post", 실패)
        app._notify_owner("재기동 사유")
        assert "재기동 사유" in app.pending_report()._path.read_text(encoding="utf-8")

    def test_발송에_성공하면_안_남긴다(self, app: Application) -> None:
        app._notify_owner("정상 보고")
        assert not app.pending_report()._path.exists()

    def test_실행기가_남은_보고를_다시_보낸다(self, app: Application, client: FakeSlackClient) -> None:
        app.pending_report().save("밀린 보고")
        app.pending_report_runner()._task()
        assert not app.pending_report()._path.exists()
        assert any("밀린 보고" in str(kwargs) for 이름, kwargs in client.calls if 이름 == "chat_postMessage")

    def test_실행기가_양쪽_묶음에_들어_있다(self, app: Application) -> None:
        """A report left by one process must still go out when only the other process is alive."""
        assert "pending_report" in app.ingress_services(lambda 사유: None).runner_names
        assert "pending_report" in app.worker_services(app.worker()).runner_names


class Test복구직후캐치업:
    """Requests arriving while Slack was unreachable never come back as socket events."""

    @staticmethod
    def 워커를_바꾼다(app: Application, 닿는다: list[bool]) -> tuple[Any, list[tuple[list[str], float | None]]]:
        from slack_cli_agent.reliability.catchup import CatchupReport

        기록: list[tuple[list[str], float | None]] = []
        워커 = app.worker()
        워커.retry_catchup = list  # type: ignore[method-assign]

        def 캐치업한다(channels: list[str], window_sec: float | None = None) -> CatchupReport:
            기록.append((channels, window_sec))
            return CatchupReport(missed=[], skipped=[], unchecked_channels=[])

        워커.catch_up = 캐치업한다  # type: ignore[method-assign]
        app._slack_reachable = lambda: 닿는다[0]  # type: ignore[method-assign]
        return 워커, 기록

    def test_계속_닿으면_캐치업하지_않는다(self, app: Application) -> None:
        워커, 기록 = self.워커를_바꾼다(app, [True])
        러너 = app.catchup_retry_runner(워커)
        러너._task()
        러너._task()
        assert 기록 == []

    def test_돌아온_회차에_캐치업한다(self, app: Application) -> None:
        닿는다 = [True]
        워커, 기록 = self.워커를_바꾼다(app, 닿는다)
        러너 = app.catchup_retry_runner(워커)
        러너._task()
        닿는다[0] = False
        러너._task()
        닿는다[0] = True
        러너._task()
        assert len(기록) == 1

    def test_끊긴_시간이_길면_창을_넓힌다(self, profile: Profile, client: FakeSlackClient) -> None:
        시각 = [1000.0]
        app = Application(profile, client, clock=lambda: 시각[0])
        닿는다 = [True]
        워커, 기록 = self.워커를_바꾼다(app, 닿는다)
        러너 = app.catchup_retry_runner(워커)
        러너._task()
        닿는다[0] = False
        러너._task()
        시각[0] += 20000.0
        닿는다[0] = True
        러너._task()
        # Outage span plus margin exceeds the default window, so that wins.
        assert 기록[0][1] == 20000.0 + 600

    def test_창은_최대값을_넘지_않는다(self, profile: Profile, client: FakeSlackClient) -> None:
        """Widening without a cap makes one pass read days of history for the whole channel."""
        시각 = [1000.0]
        app = Application(profile, client, clock=lambda: 시각[0])
        닿는다 = [True]
        워커, 기록 = self.워커를_바꾼다(app, 닿는다)
        러너 = app.catchup_retry_runner(워커)
        러너._task()
        닿는다[0] = False
        러너._task()
        시각[0] += 10_000_000.0
        닿는다[0] = True
        러너._task()
        assert 기록[0][1] == app.settings.catchup_max_window_sec


class Test복구보고:
    """Without the notice the operator learns neither that there was an outage nor that the gap was swept."""

    @staticmethod
    def 복구시킨다(app: Application) -> list[tuple[str, dict[str, Any]]]:
        from slack_cli_agent.reliability.catchup import CatchupReport

        닿는다 = [True]
        워커 = app.worker()
        워커.retry_catchup = list  # type: ignore[method-assign]
        워커.catch_up = lambda channels, window_sec=None: CatchupReport(  # type: ignore[method-assign]
            missed=[
                RequestContext(channel="C1", user="U1", ts="1.1", thread_ts="1.1", text="안녕"),
                RequestContext(channel="C1", user="U1", ts="1.2", thread_ts="1.2", text="또"),
            ],
            skipped=[],
            unchecked_channels=[],
        )
        app._slack_reachable = lambda: 닿는다[0]  # type: ignore[method-assign]
        러너 = app.catchup_retry_runner(워커)
        러너._task()
        닿는다[0] = False
        러너._task()
        닿는다[0] = True
        러너._task()
        return app._client.calls  # type: ignore[attr-defined]

    def test_복구를_소유자에게_알린다(self, app: Application, client: FakeSlackClient) -> None:
        보낸것 = [kwargs for 이름, kwargs in self.복구시킨다(app) if 이름 == "chat_postMessage"]
        assert any("연결 복구" in str(kwargs) for kwargs in 보낸것), 보낸것

    def test_캐치업으로_처리한_건수를_함께_알린다(self, app: Application, client: FakeSlackClient) -> None:
        """Without the count, a swept gap and an empty gap look the same."""
        보낸것 = [kwargs for 이름, kwargs in self.복구시킨다(app) if 이름 == "chat_postMessage"]
        assert any("2건" in str(kwargs) for kwargs in 보낸것), 보낸것

    def test_캐치업이_실패해도_복구를_알린다(self, app: Application, client: FakeSlackClient) -> None:
        """check() consumes the recovery once, so a failing catchup must not swallow the recovery notice."""
        닿는다 = [True]
        워커 = app.worker()
        워커.retry_catchup = list  # type: ignore[method-assign]

        def 캐치업이_터진다(channels: list[str], window_sec: float | None = None) -> Any:
            raise RuntimeError("슬랙 기록 조회 실패")

        워커.catch_up = 캐치업이_터진다  # type: ignore[method-assign]
        app._slack_reachable = lambda: 닿는다[0]  # type: ignore[method-assign]
        러너 = app.catchup_retry_runner(워커)
        러너._task()
        닿는다[0] = False
        러너._task()
        닿는다[0] = True
        러너._task()
        보낸것 = [kwargs for 이름, kwargs in client.calls if 이름 == "chat_postMessage"]
        assert any("연결 복구" in str(kwargs) for kwargs in 보낸것), 보낸것
        assert any("캐치업 실패" in str(kwargs) for kwargs in 보낸것), 보낸것

    def test_복구는_한_번만_알린다(self, app: Application, client: FakeSlackClient) -> None:
        """OutageTracker.check() reports a recovery for one pass only, so the wiring must notify once."""
        닿는다 = [True]
        워커, _ = Test복구직후캐치업.워커를_바꾼다(app, 닿는다)
        러너 = app.catchup_retry_runner(워커)
        러너._task()
        닿는다[0] = False
        러너._task()
        닿는다[0] = True
        러너._task()
        러너._task()
        러너._task()
        복구보고 = [
            kwargs
            for 이름, kwargs in client.calls
            if 이름 == "chat_postMessage" and "연결 복구" in str(kwargs)
        ]
        assert len(복구보고) == 1, 복구보고

    def test_MCP_서버_상태를_함께_알린다(self, app: Application, client: FakeSlackClient) -> None:
        """After a sleeping laptop wakes, this report is the only place a silently dropped MCP shows up."""
        보낸것 = [kwargs for 이름, kwargs in self.복구시킨다(app) if 이름 == "chat_postMessage"]
        assert any("MCP 서버" in str(kwargs) for kwargs in 보낸것), 보낸것

    def test_기동_못_하는_MCP_서버를_이름으로_알린다(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        profile = write_profile(
            tmp_path, mcp_servers={"없는서버": {"command": "/없는/경로/binary"}}
        )
        보낸것 = [
            kwargs for 이름, kwargs in self.복구시킨다(Application(profile, client))
            if 이름 == "chat_postMessage"
        ]
        합친것 = str(보낸것)
        assert "없는서버" in 합친것, 보낸것
        assert "도구가 빠진 채로" in 합친것, 보낸것

    def test_끊기지_않았으면_안_알린다(self, app: Application, client: FakeSlackClient) -> None:
        워커 = app.worker()
        워커.retry_catchup = list  # type: ignore[method-assign]
        app._slack_reachable = lambda: True  # type: ignore[method-assign]
        러너 = app.catchup_retry_runner(워커)
        러너._task()
        러너._task()
        assert [이름 for 이름, _ in client.calls if 이름 == "chat_postMessage"] == []

    def test_오래_끊겼으면_네트워크_수준_장애로_알린다(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        """An outage longer than capture_after_sec is below the socket layer (DNS/Wi-Fi) and says so."""
        시각 = [1000.0]
        app = Application(profile, client, clock=lambda: 시각[0])
        닿는다 = [True]
        워커, _ = Test복구직후캐치업.워커를_바꾼다(app, 닿는다)
        러너 = app.catchup_retry_runner(워커)
        러너._task()
        닿는다[0] = False
        러너._task()
        시각[0] += 300.0  # Past capture_after_sec, so this counts as a network-level outage.
        닿는다[0] = True
        러너._task()
        합친것 = str([kwargs for 이름, kwargs in client.calls if 이름 == "chat_postMessage"])
        assert "연결 복구" in 합친것
        assert "DNS" in 합친것 or "Wi-Fi" in 합친것, 합친것
        assert "5분" in 합친것, 합친것

    def test_짧게_끊겼으면_네트워크_수준_장애로_보지_않는다(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        """A short API blip must not be declared a DNS/Wi-Fi outage."""
        시각 = [1000.0]
        app = Application(profile, client, clock=lambda: 시각[0])
        닿는다 = [True]
        워커, _ = Test복구직후캐치업.워커를_바꾼다(app, 닿는다)
        러너 = app.catchup_retry_runner(워커)
        러너._task()
        닿는다[0] = False
        러너._task()
        시각[0] += 20.0  # Below capture_after_sec.
        닿는다[0] = True
        러너._task()
        합친것 = str([kwargs for 이름, kwargs in client.calls if 이름 == "chat_postMessage"])
        assert "연결 복구" in 합친것
        assert "DNS" not in 합친것 and "Wi-Fi" not in 합친것, 합친것


class Test복구시남긴보고를즉시내보낸다:
    """Recovery is the moment the unstable socket clears, so a pending report must flush in that pass."""

    def test_복구_회차에_남겨둔_보고를_보낸다(
        self, app: Application, client: FakeSlackClient
    ) -> None:
        app.pending_report().save("남겨둔_재기동_보고_XYZ")
        닿는다 = [True]
        워커, _ = Test복구직후캐치업.워커를_바꾼다(app, 닿는다)
        러너 = app.catchup_retry_runner(워커)
        러너._task()
        닿는다[0] = False
        러너._task()
        닿는다[0] = True
        러너._task()
        보낸것 = [
            kwargs
            for 이름, kwargs in client.calls
            if 이름 == "chat_postMessage" and "남겨둔_재기동_보고_XYZ" in str(kwargs)
        ]
        assert 보낸것, client.calls
        assert not (app._profile.state_dir / "pending_report.json").exists()

    def test_복구가_아니면_굳이_flush_하지_않는다(
        self, app: Application, client: FakeSlackClient
    ) -> None:
        """A normal pass belongs to the pending_report runner; flushing every pass duplicates that duty."""
        app.pending_report().save("평상_회차_보고_ABC")
        워커 = app.worker()
        워커.retry_catchup = list  # type: ignore[method-assign]
        app._slack_reachable = lambda: True  # type: ignore[method-assign]
        러너 = app.catchup_retry_runner(워커)
        러너._task()
        러너._task()
        보낸것 = [
            kwargs
            for 이름, kwargs in client.calls
            if 이름 == "chat_postMessage" and "평상_회차_보고_ABC" in str(kwargs)
        ]
        assert 보낸것 == [], 보낸것


class Test느린요청보고의기록리더:
    """Building ClaudeTranscriptReader unconditionally searches Claude transcript paths on a codex profile."""

    def test_claude_프로필은_claude_리더를_쓴다(self, tmp_path: Path, client: FakeSlackClient) -> None:
        from slack_cli_agent.engine.transcript import ClaudeTranscriptReader

        app = Application(write_profile(tmp_path), client)
        assert isinstance(app.transcript_reader(), ClaudeTranscriptReader)

    def test_codex_프로필은_claude_리더를_안_쓴다(self, tmp_path: Path, client: FakeSlackClient) -> None:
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

    def test_한_번_만든_리더를_계속_쓴다(self, app: Application) -> None:
        """Two readers would read the transcript twice."""
        assert app.transcript_reader() is app.transcript_reader()


class Test링크된스레드채널명:
    """Without this wiring the notice carries a raw channel ID; the component test passes either way."""

    LINK = "https://example.slack.com/archives/C0EXAMPLE01/p1788253544408049"

    def test_미등록_채널이면_슬랙에_조회한_이름을_쓴다(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        client.channel_names["C0EXAMPLE01"] = "운영-공지"
        app = Application(profile, client)

        note = app._linked_threads().of(self.LINK)

        assert "운영-공지" in note
        assert "C0EXAMPLE01" not in note

    def test_조회에_실패하면_채널_ID_를_쓴다(
        self, profile: Profile, client: FakeSlackClient
    ) -> None:
        client.channel_info_error = "조회 실패"
        app = Application(profile, client)

        assert "C0EXAMPLE01" in app._linked_threads().of(self.LINK)

    def test_조회_결과를_캐시한다(self, profile: Profile, client: FakeSlackClient) -> None:
        client.channel_names["C0EXAMPLE01"] = "운영-공지"
        app = Application(profile, client)

        app._linked_threads().of(self.LINK)
        app._linked_threads().of(self.LINK)

        조회 = [call for call in client.calls if call[0] == "conversations_info"]
        assert len(조회) == 1


class _비공개막힘(FakeSlackClient):
    """Fails thread lookup the way a private channel the bot was never invited to does."""

    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        self._record("conversations_replies", **kwargs)
        raise RuntimeError("channel_not_found")


class _소유자세션(FakeSlackClient):
    def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        self._record("conversations_replies", **kwargs)
        return {"messages": [{"ts": "1788253544.408049", "user": "U9", "text": "비공개 할증 요청"}]}


class Test소유자세션링크읽기조립:
    """The owner client must read links on owner turns only."""

    LINK = "https://example.slack.com/archives/C0EXAMPLE01/p1788253544408049"

    def test_소유자_턴은_사용자_세션으로_읽는다(self, profile: Profile) -> None:
        owner = _소유자세션()
        app = Application(profile, _비공개막힘(), owner_client=owner)
        note = app._linked_threads().of(self.LINK, as_owner=True)
        assert "비공개 할증 요청" in note
        assert any(c[0] == "conversations_replies" for c in owner.calls)

    def test_비소유자_턴은_사용자_세션을_부르지_않는다(self, profile: Profile) -> None:
        owner = _소유자세션()
        app = Application(profile, _비공개막힘(), owner_client=owner)
        note = app._linked_threads().of(self.LINK)
        assert "비공개 할증 요청" not in note
        assert "읽지 못했다" in note
        assert owner.calls == []

    def test_파이프라인은_비소유자_턴에_사용자_세션을_쓰지_않는다(self, profile: Profile) -> None:
        owner = _소유자세션()
        app = Application(profile, _비공개막힘(), owner_client=owner)
        hook = app.pipeline()._linked_threads
        assert hook is not None
        assert "비공개 할증 요청" not in hook(self.LINK, "C099", (), False)
        assert owner.calls == []
        assert "비공개 할증 요청" in hook(self.LINK, "C099", (), True)

    def test_사용자_세션이_없으면_소유자_턴도_봇_토큰만_쓴다(self, profile: Profile) -> None:
        app = Application(profile, _비공개막힘())
        assert "읽지 못했다" in app._linked_threads().of(self.LINK, as_owner=True)


class Test사용량확인실행기:
    """The command itself judges and alerts; what matters is that it is called, and not called unconfigured."""

    def test_프로필에_명령이_있으면_그_명령을_부른다(
        self, tmp_path: Path, client: FakeSlackClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        profile = write_profile(tmp_path, usage_check_command=["usage.py", "--check"])
        app = Application(profile, client)
        기록: list[Sequence[str]] = []

        def run(command: Sequence[str], timeout_sec: float) -> CommandResult:
            기록.append(command)
            return CommandResult(returncode=0, stdout="", stderr="")

        app._usage_check_run = run

        app.usage_check_runner()._task()  # type: ignore[attr-defined]

        assert 기록 == [("usage.py", "--check")]

    def test_명령이_없으면_아무것도_부르지_않는다(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        app = Application(write_profile(tmp_path), client)
        기록: list[Sequence[str]] = []

        def run(command: Sequence[str], timeout_sec: float) -> CommandResult:
            기록.append(command)
            return CommandResult(returncode=0, stdout="", stderr="")

        app._usage_check_run = run

        app.usage_check_runner()._task()  # type: ignore[attr-defined]

        assert 기록 == []

    def test_첫_확인은_기동_직후가_아니라_잠시_뒤에_돈다(
        self, tmp_path: Path, client: FakeSlackClient
    ) -> None:
        """The command decides how many samples it needs, so the first run waits instead of firing at startup."""
        app = Application(write_profile(tmp_path, usage_check_command=["usage.py", "--check"]), client)

        assert app.usage_check_runner().initial_delay_sec == 60

    def test_다른_주기_실행기는_기동_즉시_돈다(self, app: Application) -> None:
        """The delay applies only to the runner that asked for it."""
        지연된 = [
            이름
            for 이름 in runner_factory_names()
            if 이름 != "usage_check_runner"
            and getattr(app, 이름)(*RUNNER_ARGS[이름](app)).initial_delay_sec != 0
        ]
        assert 지연된 == []


class Test묶음자기감시:
    """A periodic runner thread can end without killing the process, so the bundle watches its threads."""

    def test_접수_묶음에_감시_주기가_붙는다(self, app: Application) -> None:
        group = app.ingress_services(lambda 사유: None)

        assert group._watch_interval_sec > 0  # type: ignore[attr-defined]

    def test_워커_묶음에도_붙는다(self, app: Application) -> None:
        group = app.worker_services(app.worker())

        assert group._watch_interval_sec > 0  # type: ignore[attr-defined]

    def test_소유자가_있으면_알림_경로가_붙는다(self, app: Application) -> None:
        group = app.ingress_services(lambda 사유: None)

        assert group._notify is not None  # type: ignore[attr-defined]


class Test끝난연결세대정리:
    """No caller for purge_done let the ledger grow without bound."""

    def test_보존_기간을_지나서_부른다(self, app: Application) -> None:
        불린값: list[float] = []

        def 기록(older_than: float) -> int:
            불린값.append(older_than)
            return 0

        app.connection_epochs().purge_done = 기록  # type: ignore[method-assign]
        app._purge_done_epochs()
        assert 불린값
        기대 = time.time() - app._settings.epoch_retention_sec
        assert abs(불린값[0] - 기대) < 5

    def test_보존_기간이_캐치업_유예보다_길다(self, app: Application) -> None:
        """Purging a generation too early destroys the evidence for sweeping that gap."""
        assert app._settings.epoch_retention_sec > app._settings.catchup_grace_sec


class Test소유자전용점검이실제로조회한다:
    """Checking the wiring alone misses whether client is a property: it ended every pass with
    'WebClient' object is not callable."""

    def test_멤버_조회가_슬랙까지_나간다(self, tmp_path: Path, client: FakeSlackClient) -> None:
        profile = write_profile(tmp_path, settings={"owner_only_channels": ["C1"]})
        app = Application(profile, client)
        app.owner_only_audit_runner()._task()
        assert [name for name, _ in client.calls if name == "conversations_members"]

    def test_봇_판정이_슬랙까지_나간다(self, tmp_path: Path, client: FakeSlackClient) -> None:
        app = Application(write_profile(tmp_path), client)
        app._is_bot_user("U1")
        assert [name for name, _ in client.calls if name == "users_info"]


class Test접수의_잠금예산:
    """Having the component is not the same as having it wired."""

    def test_접수에_잠금예산이_배선된다(self, app: Application) -> None:
        assert app.ingress()._lock_budget is not None

    def test_예산_안에서_DB_잠금_대기가_짧아진다(self, app: Application) -> None:
        예산 = app.ingress()._lock_budget
        assert 예산 is not None
        database = app.database
        기본 = int(database.connect().execute("PRAGMA busy_timeout").fetchone()[0])
        with 예산():
            안 = int(database.connect().execute("PRAGMA busy_timeout").fetchone()[0])
        assert 기본 == 30_000
        assert 안 == int(app._settings.ingress_lock_budget_sec * 1000)

    def test_예산_합이_슬랙_ACK_한도보다_짧다(self, app: Application) -> None:
        """A fully blocked pool delays the callback of every event behind it."""
        settings = app._settings
        ingress = app.ingress()
        시도 = ingress._enqueue_attempts
        잠금_접근_횟수 = 시도 + 1  # enqueue attempts plus the blocked_on_thread check
        대기 = settings.ingress_lock_budget_sec * 잠금_접근_횟수
        백오프 = sum(ingress._enqueue_retry_wait_sec * (n + 1) for n in range(시도 - 1))
        상한 = 대기 + 백오프
        assert 상한 <= 1.5, f"접수 경로 상한이 {상한:.2f}초다"


class Test소유자세션설정누락:
    """A credentials file with no user_token left the owner session off, and nothing in the log said so."""

    def test_소유자는_있는데_사용자_토큰이_없으면_경고를_남긴다(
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

    def test_xoxc_토큰에_쿠키가_없으면_소유자_세션을_만들지_않는다(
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

    def test_자격_파일의_토큰과_쿠키로_소유자_턴만_비공개_링크를_읽는다(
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
        app = Application.from_profile(profile, client=_비공개막힘(), resolver=resolver)
        owner = app._owner_client
        assert owner is not None
        assert owner.token == "xoxc-1"
        assert owner.headers["Cookie"] == "d=xoxd-2"
        app._owner_client = _소유자세션()
        hook = app.pipeline()._linked_threads
        assert hook is not None
        assert "비공개 할증 요청" not in hook(Test소유자세션링크읽기조립.LINK, "C099", (), False)
        assert app._owner_client.calls == []
        assert "비공개 할증 요청" in hook(Test소유자세션링크읽기조립.LINK, "C099", (), True)
