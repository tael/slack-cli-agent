"""Single entry-point CLI.

No subprocess is started. argv lists are passed straight to `SlackCliAgent.run()`,
calling the parser and command objects as they are, which keeps isolation and is fast.
"""

from __future__ import annotations

import inspect
import io
import json
import signal
from pathlib import Path
from types import SimpleNamespace

import pytest
from preflight_support import 통과하는_suite

from slack_cli_agent.cli import (
    BLOCKED_EXIT,
    IngressCommand,
    LearnCommand,
    RewriteCommand,
    ServerLike,
    SlackCliAgent,
    WebCommand,
    WorkerCommand,
)
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import SlackError
from slack_cli_agent.core.lifecycle import InflightCounter
from slack_cli_agent.core.services import ServiceGroup
from slack_cli_agent.learning.batch import BatchReport
from slack_cli_agent.storage.database import Database

MINIMAL_PROFILE = {
    "name": "example",
    "primary_engine": {"type": "claude", "binary": "python3", "model": "m"},
    "owner_user_id": "U1",
    "troubleshoot_channel": "C1",
}


@pytest.fixture(autouse=True)
def 자격을_환경에_둔다(monkeypatch: pytest.MonkeyPatch) -> None:
    """Autouse so tests aimed at other things do not all stop at the token gate."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-시험")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-시험")


def write_profile(profiles_dir: Path, state_dir: Path, name: str = "example", **overrides) -> Path:
    """Profile that passes the boot gate; worker and ingress run the real PreflightSuite."""
    profiles_dir.mkdir(parents=True, exist_ok=True)
    data = {**MINIMAL_PROFILE, "state_dir": str(state_dir), **overrides}
    if "work_root" not in data:
        # # conftest sets HOME to tmp_path, so places under it are blocked by WorkdirCheck.
        # # Use a sibling of the per-test tmp_path: outside home and not overlapping.
        기준 = Path(state_dir).parent
        data["work_root"] = str(기준.parent / f"{기준.name}-work")
    Path(data["work_root"]).mkdir(parents=True, exist_ok=True)
    path = profiles_dir / f"{name}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class TestPreflightCommand:
    def test_점검을_전부_통과하면_0을_돌려준다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        state_dir = tmp_path.parent / "outside_home_state"
        work_root = state_dir / "work"
        work_root.mkdir(parents=True)
        write_profile(profiles, state_dir, work_root=str(work_root))
        out = io.StringIO()
        code = SlackCliAgent().run(
            ["preflight", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert code == 0
        assert "기동 가능" in out.getvalue()

    def test_실행_파일이_없으면_78을_돌려준다(self, tmp_path: Path) -> None:
        """A manual preflight must exit with the same code as the boot gate; run.sh keys off it."""
        profiles = tmp_path / "profiles"
        write_profile(
            profiles,
            tmp_path / "state",
            primary_engine={"type": "claude", "binary": str(tmp_path / "없는파일"), "model": "m"},
        )
        out = io.StringIO()
        code = SlackCliAgent().run(
            ["preflight", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert code == BLOCKED_EXIT
        assert "기동 불가" in out.getvalue()

    def test_명령_옵션이_점검에_실제로_닿는다(self, tmp_path: Path) -> None:
        """A Suite using two values differs from the command passing them on.
        Suite-level tests pass even if the command drops or swaps them.
        """
        profiles = tmp_path / "profiles"
        state_dir = tmp_path.parent / "outside_home_state2"
        work_root = state_dir / "work"
        work_root.mkdir(parents=True)
        write_profile(profiles, state_dir, work_root=str(work_root))
        out = io.StringIO()
        code = SlackCliAgent().run(
            [
                "preflight",
                "--profile",
                "example",
                "--profile-dir",
                str(profiles),
                "--required-prompt",
                "없는프롬프트",
                "--extra-workdir",
                "없는하위자리",
            ],
            stdout=out,
        )
        줄 = {
            line.split(" : ")[0].split("] ")[-1]: line
            for line in out.getvalue().splitlines()
            if " : " in line
        }
        assert code == BLOCKED_EXIT
        # # Check which probe reads which value. Asserting only inclusion passes even
        # # when the two options are swapped.
        assert "없는프롬프트" in 줄["prompt_files"]
        assert "없는하위자리" in 줄["workdir"]

    def test_점검_결과가_이름과_함께_한_줄씩_나온다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(
            profiles,
            tmp_path / "state",
            primary_engine={"type": "claude", "binary": str(tmp_path / "없는파일"), "model": "m"},
        )
        out = io.StringIO()
        SlackCliAgent().run(
            ["preflight", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert "engine_binary" in out.getvalue()

    def test_엔진_홈에_자격이_없으면_기동_불가로_나온다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        홈 = tmp_path / "codex-home"
        홈.mkdir()
        write_profile(
            profiles,
            tmp_path / "state",
            primary_engine={
                "type": "codex",
                "binary": "python3",
                "model": "m",
                "home_dir": str(홈),
            },
        )
        out = io.StringIO()
        code = SlackCliAgent().run(
            ["preflight", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert code == BLOCKED_EXIT
        assert "engine_home_credentials" in out.getvalue()
        assert "auth.json" in out.getvalue()

    def test_프로필을_못_찾으면_알리고_차단_코드를_돌려준다(self, tmp_path: Path) -> None:
        out = io.StringIO()
        code = SlackCliAgent().run(
            ["preflight", "--profile", "없는프로필", "--profile-dir", str(tmp_path)], stdout=out
        )
        assert code == BLOCKED_EXIT
        assert "없는프로필" in out.getvalue()


class TestMigrateCommand:
    def test_마이그레이션을_적용하고_버전을_알린다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        state_dir = tmp_path / "state"
        write_profile(profiles, state_dir)
        out = io.StringIO()
        code = SlackCliAgent().run(
            ["migrate", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert code == 0
        assert "적용" in out.getvalue()
        db = Database(state_dir / "state.db")
        assert db.connect().execute("PRAGMA user_version").fetchone()[0] > 0

    def test_이미_최신이면_다시_불러도_그대로임을_알린다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        state_dir = tmp_path / "state"
        write_profile(profiles, state_dir)
        first = io.StringIO()
        SlackCliAgent().run(
            ["migrate", "--profile", "example", "--profile-dir", str(profiles)], stdout=first
        )
        second = io.StringIO()
        code = SlackCliAgent().run(
            ["migrate", "--profile", "example", "--profile-dir", str(profiles)], stdout=second
        )
        assert code == 0
        assert "이미 최신" in second.getvalue()


class TestChannelsCommand:
    def test_등록된_채널이_없으면_그렇게_알린다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        out = io.StringIO()
        code = SlackCliAgent().run(
            ["channels", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert code == 0
        assert "없다" in out.getvalue()

    def test_등록된_채널을_나열한다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        state_dir = tmp_path / "state"
        write_profile(profiles, state_dir)
        channels_path = state_dir / "channels.json"
        channels_path.parent.mkdir(parents=True, exist_ok=True)
        channels_path.write_text(
            json.dumps({"C1": {"name": "일반", "mode": "default"}}), encoding="utf-8"
        )
        out = io.StringIO()
        code = SlackCliAgent().run(
            ["channels", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert code == 0
        text = out.getvalue()
        assert "C1" in text
        assert "일반" in text


class TestCliParserContract:
    def test_명령어가_없으면_2로_끝난다(self) -> None:
        with pytest.raises(SystemExit) as exc:
            SlackCliAgent().run([])
        assert exc.value.code == 2

    def test_알_수_없는_명령어면_2로_끝난다(self) -> None:
        with pytest.raises(SystemExit) as exc:
            SlackCliAgent().run(["없는명령"])
        assert exc.value.code == 2

    def test_등록된_명령_이름_전부를_안다(self) -> None:
        cli = SlackCliAgent()
        assert {"preflight", "migrate", "channels"} <= set(cli.command_names())


class FakeGateway:

    def __init__(self, raise_on_start: Exception | None = None) -> None:
        self.start_calls: list[str] = []
        self._raise_on_start = raise_on_start

    def start(self, app_token: str) -> None:
        self.start_calls.append(app_token)
        if self._raise_on_start is not None:
            raise self._raise_on_start


class FakeIngress:

    def __init__(self) -> None:
        self.registered_with: object | None = None

    def register(self, gateway: object) -> None:
        self.registered_with = gateway


class FakeRefresher:

    def __init__(self) -> None:
        self.start_calls = 0
        self.stop_calls = 0

    name = "fake"

    def start(self) -> None:
        self.start_calls += 1

    def stop(self) -> None:
        self.stop_calls += 1

    def join(self, timeout: float | None = None) -> None:
        return None

    def is_running(self) -> bool:
        return self.start_calls > self.stop_calls


class FakeApplication:

    def __init__(
        self,
        gateway: FakeGateway | None = None,
        ingress: FakeIngress | None = None,
        worker: object | None = None,
        channel_ids: list[str] | None = None,
    ) -> None:
        self.identity = SimpleNamespace(known=True)
        self._gateway = gateway if gateway is not None else FakeGateway()
        self._ingress = ingress if ingress is not None else FakeIngress()
        self._worker = worker
        self._channel_ids = channel_ids if channel_ids is not None else []
        self.gateway_calls = 0
        self.close_calls = 0
        self.connection_watch_calls = 0
        self._roster_refresher = FakeRefresher()
        self.snapshot_runner = FakeRefresher()
        self.watch_runner_ = FakeRefresher()
        self.health_runner_ = FakeRefresher()
        self.purge_runner_ = FakeRefresher()
        self.catchup_retry_runner_ = FakeRefresher()
        self.health_restart: object | None = None
        self.restarter_calls = 0
        self.shutdown_marks = 0
        self.ingress_services_calls = 0
        self.worker_services_calls = 0
        self.worker_services_arg: object | None = None
        self.settings = RuntimeSettings()

    def ingress_services(self, restart: object) -> ServiceGroup:
        self.ingress_services_calls += 1
        self.health_restart = restart
        return ServiceGroup([self.health_runner_, self._roster_refresher], name="ingress")

    def worker_services(self, worker: object) -> ServiceGroup:
        self.worker_services_calls += 1
        self.worker_services_arg = worker
        return ServiceGroup(
            [
                self.snapshot_runner,
                self.watch_runner_,
                self.purge_runner_,
                self.catchup_retry_runner_,
            ],
            name="worker",
        )

    def state_snapshot_runner(self) -> FakeRefresher:
        return self.snapshot_runner

    def watch_runner(self) -> FakeRefresher:
        return self.watch_runner_

    def job_purge_runner(self) -> FakeRefresher:
        return self.purge_runner_

    def health_runner(self, restart: object) -> FakeRefresher:
        self.health_restart = restart
        return self.health_runner_

    def self_restarter(self) -> object:
        self.restarter_calls += 1
        return lambda reason: None

    def mark_shutting_down(self) -> None:
        self.shutdown_marks += 1

    def roster_refresher(self) -> FakeRefresher:
        return self._roster_refresher

    def connection_watch(self) -> object:
        self.connection_watch_calls += 1
        return object()

    def gateway(self) -> FakeGateway:
        self.gateway_calls += 1
        return self._gateway

    def ingress(self) -> FakeIngress:
        return self._ingress

    def worker(self, worker_id: str) -> object:
        return self._worker

    def channel_ids(self) -> list[str]:
        return self._channel_ids

    def close(self) -> None:
        self.close_calls += 1


class TestIngressRosterRefresh:
    """Ingress starts the roster refresher.

    The worker's prompt assembly consumes the roster file, but ingress owns refreshing it:
    workers can be many, and running it there would have several processes write the same
    file at once. Ingress is one per socket connection.

    If it never starts, the roster file is never created and the prompt section is always empty.
    """

    def test_기동_전에_명부_갱신기를_시작한다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication()
        cli = SlackCliAgent(
            [
                IngressCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        cli.run(
            [
                "ingress",
                "--profile",
                "example",
                "--profile-dir",
                str(profiles),
                "--app-token",
                "xapp-토큰",
            ],
            stdout=io.StringIO(),
        )
        assert app.roster_refresher().start_calls == 1

    def test_토큰이_없으면_갱신기를_시작하지_않는다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication()
        cli = SlackCliAgent(
            [
                IngressCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        code = cli.run(
            ["ingress", "--profile", "example", "--profile-dir", str(profiles)],
            stdout=io.StringIO(),
        )
        assert code == BLOCKED_EXIT
        assert app.roster_refresher().start_calls == 0


class TestIngressConnectionWatch:
    """Ingress turns the connection watch on.

    Without it, no socket error is ever counted. The socket connection exists only in
    ingress, so if it is not started here it is started nowhere.
    """

    def test_기동_전에_연결_감시를_켠다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication()
        cli = SlackCliAgent(
            [
                IngressCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        cli.run(
            [
                "ingress",
                "--profile",
                "example",
                "--profile-dir",
                str(profiles),
                "--app-token",
                "xapp-토큰",
            ],
            stdout=io.StringIO(),
        )
        assert app.connection_watch_calls == 1

    def test_토큰이_없으면_감시를_켜지_않는다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without a token startup does not happen at all, so the watch is not started either.

        Starting it anyway would attach only a logger handler to a process that exits soon.
        """
        monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication()
        cli = SlackCliAgent(
            [
                IngressCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        code = cli.run(
            ["ingress", "--profile", "example", "--profile-dir", str(profiles)],
            stdout=io.StringIO(),
        )
        assert code == BLOCKED_EXIT
        assert app.connection_watch_calls == 0


class FakeWorker:

    def __init__(self, stop_after_run_once: int | None = None) -> None:
        self.inflight = InflightCounter()
        self.calls: list[str] = []
        self.reclaim_calls = 0
        self.run_once_calls = 0
        self.catch_up_calls: list[list[str]] = []
        self.shutdown_calls = 0
        self._stop_after_run_once = stop_after_run_once
        self.stop_checks: list[object] = []

    def run_forever(self, should_stop) -> None:
        self.stop_checks.append(should_stop)
        self.calls.append("run_forever")
        while not should_stop():
            self.run_once()

    def reclaim(self) -> None:
        self.reclaim_calls += 1
        self.calls.append("reclaim")

    def run_once(self) -> bool:
        self.run_once_calls += 1
        self.calls.append("run_once")
        if (
            self._stop_after_run_once is not None
            and self.run_once_calls >= self._stop_after_run_once
        ):
            raise KeyboardInterrupt
        return True

    def catch_up(self, channels: list[str]) -> None:
        self.catch_up_calls.append(channels)
        self.calls.append("catch_up")

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.calls.append("shutdown")


class TestIngressCommand:
    def test_등록후_시작한다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication()
        cli = SlackCliAgent(
            [
                IngressCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        out = io.StringIO()
        code = cli.run(
            [
                "ingress",
                "--profile",
                "example",
                "--profile-dir",
                str(profiles),
                "--app-token",
                "xapp-토큰",
            ],
            stdout=out,
        )
        assert code == 0
        assert app._ingress.registered_with is app._gateway
        assert app._gateway.start_calls == ["xapp-토큰"]

    def test_게이트웨이를_한번만_얻는다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication()
        cli = SlackCliAgent(
            [
                IngressCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        out = io.StringIO()
        cli.run(
            [
                "ingress",
                "--profile",
                "example",
                "--profile-dir",
                str(profiles),
                "--app-token",
                "xapp-토큰",
            ],
            stdout=out,
        )
        assert app.gateway_calls == 1

    def test_토큰이_없으면_시작하지_않고_차단_코드를_돌려준다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication()
        cli = SlackCliAgent(
            [
                IngressCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        out = io.StringIO()
        code = cli.run(
            ["ingress", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert code == BLOCKED_EXIT
        assert app._gateway.start_calls == []

    def test_환경변수만_있어도_기동한다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-환경변수")
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication()
        cli = SlackCliAgent(
            [
                IngressCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        out = io.StringIO()
        code = cli.run(
            ["ingress", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert code == 0
        assert app._gateway.start_calls == ["xapp-환경변수"]

    def test_시작이_예외를_내도_close가_불린다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        gateway = FakeGateway(raise_on_start=RuntimeError("연결 실패"))
        app = FakeApplication(gateway=gateway)
        cli = SlackCliAgent(
            [
                IngressCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        out = io.StringIO()
        with pytest.raises(RuntimeError):
            cli.run(
                [
                    "ingress",
                    "--profile",
                    "example",
                    "--profile-dir",
                    str(profiles),
                    "--app-token",
                    "xapp-토큰",
                ],
                stdout=out,
            )
        assert app.close_calls == 1


class TestWorkerCommand:
    def test_reclaim_먼저_부르고_처리를_시작한다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        worker = FakeWorker(stop_after_run_once=1)
        app = FakeApplication(worker=worker)
        cli = SlackCliAgent(
            [
                WorkerCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        out = io.StringIO()
        code = cli.run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert code == 0
        assert worker.calls[0] == "reclaim"
        assert worker.calls.index("reclaim") < worker.calls.index("run_forever")

    def test_once_주면_run_once가_한번만_불린다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        worker = FakeWorker()
        app = FakeApplication(worker=worker)
        cli = SlackCliAgent(
            [
                WorkerCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        out = io.StringIO()
        code = cli.run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles), "--once"], stdout=out
        )
        assert code == 0
        assert worker.run_once_calls == 1

    def test_기동하면_플래그_없이도_캐치업한다(self, tmp_path: Path) -> None:
        """Startup runs catch-up even without a flag.

        Mentions that arrive during a restart are not redelivered as socket events. Without
        catch-up those requests are handled on no path. If a flag were required, forgetting
        it in production would lose them.
        """
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        worker = FakeWorker()
        app = FakeApplication(worker=worker, channel_ids=["C1", "C2"])
        cli = SlackCliAgent(
            [
                WorkerCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        cli.run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles), "--once"],
            stdout=io.StringIO(),
        )
        assert worker.catch_up_calls == [["C1", "C2"]]

    def test_상시_실행은_캐치업을_기다리지_않고_바로_집는다(self, tmp_path: Path) -> None:
        """Startup catch-up is owned by worker_services; do not repeat it synchronously here."""
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        worker = FakeWorker(stop_after_run_once=1)
        app = FakeApplication(worker=worker, channel_ids=["C1", "C2"])
        cli = SlackCliAgent(
            [
                WorkerCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        cli.run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles)],
            stdout=io.StringIO(),
        )
        assert worker.catch_up_calls == []
        assert worker.calls[:2] == ["reclaim", "run_forever"]

    def test_no_catch_up_을_주면_안_캐치업한다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        worker = FakeWorker()
        app = FakeApplication(worker=worker, channel_ids=["C1", "C2"])
        cli = SlackCliAgent(
            [
                WorkerCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        cli.run(
            [
                "worker",
                "--profile",
                "example",
                "--profile-dir",
                str(profiles),
                "--once",
                "--no-catch-up",
            ],
            stdout=io.StringIO(),
        )
        assert worker.catch_up_calls == []

    def test_KeyboardInterrupt가_나면_shutdown이_불리고_0을_돌려준다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        worker = FakeWorker(stop_after_run_once=2)
        app = FakeApplication(worker=worker)
        cli = SlackCliAgent(
            [
                WorkerCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        out = io.StringIO()
        code = cli.run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert code == 0
        assert worker.run_once_calls == 2
        assert worker.shutdown_calls == 1

    def test_shutdown과_close가_한번씩만_불린다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        worker = FakeWorker()
        app = FakeApplication(worker=worker)
        cli = SlackCliAgent(
            [
                WorkerCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        out = io.StringIO()
        cli.run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles), "--once"], stdout=out
        )
        assert worker.shutdown_calls == 1
        assert app.close_calls == 1


class TestWorkerCommandPid기록:
    def test_실행중_worker_pid파일에_현재_pid가_있고_종료후_지워진다(
        self, tmp_path: Path
    ) -> None:
        import os

        profiles = tmp_path / "profiles"
        state_dir = tmp_path / "state"
        write_profile(profiles, state_dir)

        seen: dict[str, str] = {}

        class 기록워커(FakeWorker):
            def run_once(self) -> bool:
                pid_path = state_dir / "worker.pid"
                if pid_path.exists():
                    seen["content"] = pid_path.read_text().strip()
                return super().run_once()

        worker = 기록워커(stop_after_run_once=1)
        app = FakeApplication(worker=worker)
        cli = SlackCliAgent(
            [
                WorkerCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        code = cli.run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles), "--once"],
            stdout=io.StringIO(),
        )
        assert code == 0
        assert seen.get("content") == str(os.getpid())
        assert not (state_dir / "worker.pid").exists()

    def test_worker_id별로_다른_파일에_쓴다(self, tmp_path: Path) -> None:
        import os

        profiles = tmp_path / "profiles"
        state_dir = tmp_path / "state"
        write_profile(profiles, state_dir)

        seen: dict[str, bool] = {}

        class 기록워커(FakeWorker):
            def run_once(self) -> bool:
                seen["worker2"] = (state_dir / "worker2.pid").read_text().strip() == str(
                    os.getpid()
                )
                return super().run_once()

        worker = 기록워커(stop_after_run_once=1)
        app = FakeApplication(worker=worker)
        cli = SlackCliAgent(
            [
                WorkerCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        code = cli.run(
            [
                "worker",
                "--profile",
                "example",
                "--profile-dir",
                str(profiles),
                "--once",
                "--worker-id",
                "worker2",
            ],
            stdout=io.StringIO(),
        )
        assert code == 0
        assert seen.get("worker2") is True


class TestWorkerCommand종료신호:
    """SIGTERM finishes the in-flight request, then exits.

    Only KeyboardInterrupt (SIGINT) used to be handled. Deploy scripts and process
    managers send SIGTERM; without handling it the worker dies on the spot, and the job
    it had picked stays claimed in the queue until the next worker's stall cutoff.
    """

    def _run(self, tmp_path: Path, worker: FakeWorker, registered: list) -> int:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication(worker=worker)
        command = WorkerCommand(
            preflight_suite_factory=통과하는_suite,
            application_factory=lambda profile, _resolver: app,
            signal_register=lambda sig, handler: registered.append((sig, handler)),
        )
        return SlackCliAgent([command]).run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles)], stdout=io.StringIO()
        )

    def test_SIGTERM과_SIGINT를_등록한다(self, tmp_path: Path) -> None:
        registered: list = []
        self._run(tmp_path, FakeWorker(stop_after_run_once=1), registered)
        assert [sig for sig, _ in registered] == [signal.SIGTERM, signal.SIGINT]

    def test_종료_신호를_받으면_반복이_끝나고_정리한다(self, tmp_path: Path) -> None:
        registered: list = []
        worker = FakeWorker()
        original_run_once = worker.run_once

        def 신호와_함께(self_worker=worker):
            result = original_run_once()
            for _sig, handler in registered:
                handler(15, None)
            return result

        worker.run_once = 신호와_함께  # type: ignore[method-assign]
        code = self._run(tmp_path, worker, registered)
        assert code == 0
        assert worker.run_once_calls == 1
        assert worker.shutdown_calls == 1


class TestPreflight소유자설정경고:
    """Startup check really reports channel settings that do not apply to the owner.

    A check that is built but not added to the list never runs on any startup.
    Someone changes the setting and then hunts for why nothing changed.
    """

    def test_점검_목록에_들어간다(self, tmp_path: Path) -> None:
        from slack_cli_agent.preflight.checks import OwnerSettingsInertCheck

        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        out = io.StringIO()
        SlackCliAgent().run(
            ["preflight", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert OwnerSettingsInertCheck().name in out.getvalue()


class TestWorkerCommand상태기록:
    """Status record really updates while the worker runs.

    A recorder that is built but not scheduled leaves the file unchanged forever.
    """

    def test_주기_실행기를_띄우고_종료_때_멈춘다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication(worker=FakeWorker(stop_after_run_once=1))
        command = WorkerCommand(
            preflight_suite_factory=통과하는_suite,
            application_factory=lambda profile, _resolver: app,
            signal_register=lambda sig, handler: None,
        )
        SlackCliAgent([command]).run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles)], stdout=io.StringIO()
        )
        assert app.snapshot_runner.start_calls == 1
        assert app.snapshot_runner.stop_calls == 1

    def test_종료_신호를_상태_기록에_알린다(self, tmp_path: Path) -> None:
        """Without the notice, a reader of only the status file cannot tell a stopped
        process from one that is shutting down.
        """
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication(worker=FakeWorker(stop_after_run_once=1))
        registered: list = []
        command = WorkerCommand(
            preflight_suite_factory=통과하는_suite,
            application_factory=lambda profile, _resolver: app,
            signal_register=lambda sig, handler: registered.append(handler),
        )
        SlackCliAgent([command]).run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles)], stdout=io.StringIO()
        )
        registered[0](signal.SIGTERM, None)
        assert app.shutdown_marks == 1


class TestWorkerCommand감시확인:
    """The worker runs the executor that periodically checks registered watches.

    With only a registration path and no executor started, nobody checks queued entries.
    """

    def test_주기_실행기를_띄우고_종료_때_멈춘다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication(worker=FakeWorker(stop_after_run_once=1))
        command = WorkerCommand(
            preflight_suite_factory=통과하는_suite,
            application_factory=lambda profile, _resolver: app,
            signal_register=lambda sig, handler: None,
        )
        SlackCliAgent([command]).run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles)], stdout=io.StringIO()
        )
        assert app.watch_runner_.start_calls == 1
        assert app.watch_runner_.stop_calls == 1

    def test_한_번만_처리하는_실행에서도_멈춘다(self, tmp_path: Path) -> None:
        """Without stopping, the watch thread outlives the worker and the process never ends."""
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication(worker=FakeWorker())
        command = WorkerCommand(
            preflight_suite_factory=통과하는_suite,
            application_factory=lambda profile, _resolver: app,
            signal_register=lambda sig, handler: None,
        )
        SlackCliAgent([command]).run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles), "--once"],
            stdout=io.StringIO(),
        )
        assert app.watch_runner_.stop_calls == 1


class TestIngress연결점검주기:
    """Ingress runs the connection check periodically.

    Attaching a handler that counts errors is different from checking whether the count
    exceeded the limit. If the check never runs, no restart fires however many socket
    errors occur.
    """

    @staticmethod
    def _기동한다(tmp_path: Path, app: FakeApplication, token: bool = True) -> int:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        cli = SlackCliAgent(
            [
                IngressCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        )
        argv = ["ingress", "--profile", "example", "--profile-dir", str(profiles)]
        if token:
            argv += ["--app-token", "xapp-토큰"]
        return cli.run(argv, stdout=io.StringIO())

    def test_기동하면_점검_주기실행기를_시작한다(self, tmp_path: Path) -> None:
        app = FakeApplication()
        self._기동한다(tmp_path, app)
        assert app.health_runner_.start_calls == 1

    def test_끝날때_점검_주기실행기를_멈춘다(self, tmp_path: Path) -> None:
        """Without stopping, that thread keeps calling the Slack API after shutdown finished."""
        app = FakeApplication()
        self._기동한다(tmp_path, app)
        assert app.health_runner_.stop_calls == 1

    def test_재기동_동작을_함께_넘긴다(self, tmp_path: Path) -> None:
        """Without passing it, only a verdict is produced and nothing happens."""
        app = FakeApplication()
        self._기동한다(tmp_path, app)
        assert app.restarter_calls == 1
        assert callable(app.health_restart)

    def test_토큰이_없으면_시작하지_않는다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
        app = FakeApplication()
        assert self._기동한다(tmp_path, app, token=False) == BLOCKED_EXIT
        assert app.health_runner_.start_calls == 0


class TestWorker빈큐대기:
    """The worker command does not poll an empty queue without pausing.

    Repeating `run_once()` as is keeps querying SQLite even when the queue is empty. The
    worker owns the loop that includes waiting, so the assembly must use that path;
    looping directly here drops the wait.
    """

    @staticmethod
    def _돌린다(tmp_path: Path, worker: FakeWorker, once: bool = False) -> int:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication(worker=worker)
        cli = SlackCliAgent(
            [
                WorkerCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                    signal_register=lambda signum, handler: None,
                )
            ]
        )
        argv = ["worker", "--profile", "example", "--profile-dir", str(profiles)]
        if once:
            argv.append("--once")
        return cli.run(argv, stdout=io.StringIO())

    def test_반복은_워커에_맡긴다(self, tmp_path: Path) -> None:
        worker = FakeWorker(stop_after_run_once=2)
        self._돌린다(tmp_path, worker)
        assert "run_forever" in worker.calls

    def test_종료신호를_중단_판정으로_넘긴다(self, tmp_path: Path) -> None:
        """Without passing it, the loop does not end even after a shutdown signal."""
        worker = FakeWorker(stop_after_run_once=2)
        self._돌린다(tmp_path, worker)
        assert worker.stop_checks and callable(worker.stop_checks[0])

    def test_once_면_한_번만_처리한다(self, tmp_path: Path) -> None:
        worker = FakeWorker()
        self._돌린다(tmp_path, worker, once=True)
        assert worker.run_once_calls == 1
        assert "run_forever" not in worker.calls


class TestWorker끝난작업정리:
    """The worker periodically cleans up finished jobs.

    Without it, completed and failed rows pile up and the jobs table grows without
    bound. With several workers, deletion conditions are identical so they do not conflict.
    """

    @staticmethod
    def _돌린다(tmp_path: Path, worker: FakeWorker) -> FakeApplication:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication(worker=worker)
        cli = SlackCliAgent(
            [
                WorkerCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                    signal_register=lambda signum, handler: None,
                )
            ]
        )
        cli.run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles)],
            stdout=io.StringIO(),
        )
        return app

    def test_기동하면_정리를_시작한다(self, tmp_path: Path) -> None:
        app = self._돌린다(tmp_path, FakeWorker(stop_after_run_once=1))
        assert app.purge_runner_.start_calls == 1

    def test_끝날때_정리를_멈춘다(self, tmp_path: Path) -> None:
        app = self._돌린다(tmp_path, FakeWorker(stop_after_run_once=1))
        assert app.purge_runner_.stop_calls == 1


class Test주기실행기를묶음으로띄운다:
    """Starting executors by hand in the CLI would miss new ones when they are added.

    With the bundle, adding one to `Application` alone gets startup and shutdown together,
    and omissions are caught by the cross-check test in `test_application_services.py`.
    """

    def test_접수는_묶음을_기동한다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication()
        SlackCliAgent(
            [
                IngressCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                )
            ]
        ).run(
            [
                "ingress",
                "--profile",
                "example",
                "--profile-dir",
                str(profiles),
                "--app-token",
                "xapp-토큰",
            ],
            stdout=io.StringIO(),
        )
        assert app.ingress_services_calls == 1

    def test_워커는_묶음을_기동한다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        app = FakeApplication(worker=FakeWorker())
        SlackCliAgent(
            [
                WorkerCommand(
                    preflight_suite_factory=통과하는_suite,
                    application_factory=lambda profile, _resolver: app,
                    signal_register=lambda signum, handler: None,
                )
            ]
        ).run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles), "--once"],
            stdout=io.StringIO(),
        )
        assert app.worker_services_calls == 1


class FakeLearningBatch:
    def __init__(self, report: object) -> None:
        self.days: list[str | None] = []
        self._report = report

    def run(self, day: str | None = None) -> object:
        self.days.append(day)
        return self._report


class FakeLearningApplication:

    def __init__(self, batch: FakeLearningBatch) -> None:
        self._batch = batch
        self.close_calls = 0

    def learning_batch(self) -> FakeLearningBatch:
        return self._batch

    def close(self) -> None:
        self.close_calls += 1


class TestLearnCommand:
    """Matches the path that used to run `learn.py` by hand.

    Calls the same batch as the worker's periodic executor. If the manual side used
    different code, the two would behave differently.
    """

    def _run(self, tmp_path: Path, report: object, extra: list[str] | None = None):
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        batch = FakeLearningBatch(report)
        app = FakeLearningApplication(batch)
        command = LearnCommand(application_factory=lambda profile, _resolver: app)
        out = io.StringIO()
        code = SlackCliAgent([command]).run(
            ["learn", "--profile", "example", "--profile-dir", str(profiles), *(extra or [])],
            stdout=out,
        )
        return code, batch, app, out.getvalue()

    def test_날짜를_안_주면_배치가_정한다(self, tmp_path: Path) -> None:
        report = BatchReport(day="2026-09-14", ran=True, reason="", proposal=None)
        code, batch, app, _ = self._run(tmp_path, report)
        assert code == 0
        assert batch.days == [None]
        assert app.close_calls == 1

    def test_날짜를_주면_그날을_돌린다(self, tmp_path: Path) -> None:
        report = BatchReport(day="2026-09-01", ran=True, reason="", proposal=None)
        _, batch, _, _ = self._run(tmp_path, report, ["--day", "2026-09-01"])
        assert batch.days == ["2026-09-01"]

    def test_돌지_않았으면_사유를_출력하고_1을_돌려준다(self, tmp_path: Path) -> None:
        """Silently returning 0 would read as having run, judging only from the launchd record."""
        report = BatchReport(day="2026-09-14", ran=False, reason="응답 기록이 없다", proposal=None)
        code, _, _, text = self._run(tmp_path, report)
        assert code == 1
        assert "응답 기록이 없다" in text

    def test_알림을_못_보냈으면_그_사실을_출력한다(self, tmp_path: Path) -> None:
        report = BatchReport(
            day="2026-09-14",
            ran=True,
            reason="",
            proposal=None,
            applied={"잡담": 2},
            notified=False,
        )
        code, _, _, text = self._run(tmp_path, report)
        assert code == 0
        assert "잡담 2" in text
        assert "알리지 못했다" in text


class FakePublisher:
    def __init__(self, blocks: list[str] | Exception) -> None:
        self.calls: list[tuple[str, str, str, bool]] = []
        self._blocks = blocks

    def update(self, channel: str, ts: str, body: str, *, rich: bool) -> list[str]:
        self.calls.append((channel, ts, body, rich))
        if isinstance(self._blocks, Exception):
            raise self._blocks
        return self._blocks


class FakeRewriteApplication:
    def __init__(self, publisher: FakePublisher) -> None:
        self._publisher = publisher
        self.close_calls = 0

    def publisher(self) -> FakePublisher:
        return self._publisher

    def close(self) -> None:
        self.close_calls += 1


class TestRewriteCommand:
    def _run(
        self,
        tmp_path: Path,
        blocks: list[str] | Exception,
        *,
        channels: dict | None = None,
        argv: list[str] | None = None,
        body: str = "교정본",
    ):
        profiles = tmp_path / "profiles"
        state_dir = tmp_path / "state"
        write_profile(profiles, state_dir)
        (state_dir).mkdir(parents=True, exist_ok=True)
        (state_dir / "channels.json").write_text(
            json.dumps({"C1": {"name": "회의방", "rich": True}} if channels is None else channels),
            encoding="utf-8",
        )
        교정본 = tmp_path / "fix.md"
        교정본.write_text(body, encoding="utf-8")
        publisher = FakePublisher(blocks)
        app = FakeRewriteApplication(publisher)
        command = RewriteCommand(application_factory=lambda profile, _resolver: app)
        out = io.StringIO()
        code = SlackCliAgent([command]).run(
            argv or [
                "rewrite", "--profile", "example", "--profile-dir", str(profiles),
                "--channel", "C1", "--update", "100.0", str(교정본),
            ],
            stdout=out,
        )
        return code, publisher, app, out.getvalue()

    def test_채널_표기_규약으로_갱신하고_블록_종류를_출력한다(self, tmp_path: Path) -> None:
        code, publisher, app, text = self._run(tmp_path, ["markdown"])
        assert code == 0
        assert publisher.calls == [("C1", "100.0", "교정본", True)]
        assert json.loads(text) == {
            "ok": True, "channel": "C1", "ts": "100.0", "blocks": ["markdown"],
        }
        assert app.close_calls == 1

    def test_평문_채널은_리치로_갱신하지_않는다(self, tmp_path: Path) -> None:
        """Guessing the notation convention would make the display differ before and after correction."""
        _, publisher, _, _ = self._run(
            tmp_path, [], channels={"C1": {"name": "회의방", "rich": False}}
        )
        assert publisher.calls[0][3] is False

    def test_등록되지_않은_채널은_거부한다(self, tmp_path: Path) -> None:
        code, publisher, _, text = self._run(tmp_path, ["markdown"], channels={})
        assert code == 2
        assert publisher.calls == []
        assert "표기 규약을 모른다" in text

    def test_교정본_파일이_없으면_거부한다(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        publisher = FakePublisher(["markdown"])
        app = FakeRewriteApplication(publisher)
        out = io.StringIO()
        code = SlackCliAgent([RewriteCommand(lambda profile, _resolver: app)]).run(
            [
                "rewrite", "--profile", "example", "--profile-dir", str(profiles),
                "--channel", "C1", "--update", "100.0", str(tmp_path / "없는파일.md"),
            ],
            stdout=out,
        )
        assert code == 2
        assert publisher.calls == []
        assert "읽지 못했다" in out.getvalue()

    def test_갱신_실패는_ok_거짓으로_출력하고_2를_돌려준다(self, tmp_path: Path) -> None:
        """This is the value the check report reads. Passing over a failure silently would
        report an unfixed item as fixed.
        """
        code, _, app, text = self._run(tmp_path, SlackError("교정본이 한 메시지에 들어가지 않는다"))
        assert code == 2
        결과 = json.loads(text)
        assert 결과["ok"] is False
        assert "한 메시지에 들어가지 않는다" in 결과["error"]
        assert app.close_calls == 1


class FakeWebServer:
    def __init__(self) -> None:
        self.started = 0
        self.stopped = 0

    @property
    def port(self) -> int:
        return 8787

    def start(self) -> None:
        self.started += 1

    def serve_forever(self) -> None:
        raise KeyboardInterrupt

    def stop(self) -> None:
        self.stopped += 1


class Test웹서버계약:
    """A double that diverges from the real thing lets tests pass while execution dies.

    This actually happened: the command called serve_forever, which only the double had,
    and the server ended with an exception right after startup while every test passed.
    """

    @staticmethod
    def _빠진_멤버(target: object) -> list[str]:
        """Names of ServerLike members missing from target.

        isinstance is not used: runtime_checkable on 3.11 reads attributes with hasattr, so
        a port attribute that raises before startup would be treated as absent. getattr_static
        does not execute attributes, so the result is the same across versions.
        """
        members = [n for n in vars(ServerLike) if not n.startswith("_")]
        assert members, "ServerLike 멤버를 읽지 못했다"
        missing = []
        for name in members:
            try:
                inspect.getattr_static(target, name)
            except AttributeError:
                missing.append(name)
        return missing

    def test_실물_서버가_명령이_부르는_계약을_만족한다(self, tmp_path: Path) -> None:
        from slack_cli_agent.web.server import WebServer

        server = WebServer(port=0, router=None)  # type: ignore[arg-type]  # only the contract is checked
        assert self._빠진_멤버(server) == []

    def test_대역도_같은_계약을_만족한다(self) -> None:
        assert self._빠진_멤버(FakeWebServer()) == []
        assert isinstance(FakeWebServer(), ServerLike)


class TestWebCommand:
    """The command that starts the settings console. Unlike other commands it does not
    require a single profile.

    One server sees every profile. With a server per bot, a person would have to remember
    which port is which bot each time the screen is opened.
    """

    def _run(self, tmp_path: Path, server: FakeWebServer, extra: list[str] | None = None) -> int:
        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        command = WebCommand(console_factory=lambda dirs, port: server)
        out = io.StringIO()
        return SlackCliAgent([command]).run(
            ["web", "--profile-dir", str(profiles), *(extra or [])], stdout=out
        )

    def test_서버를_띄우고_끝나면_멈춘다(self, tmp_path: Path) -> None:
        server = FakeWebServer()
        assert self._run(tmp_path, server) == 0
        assert server.started == 1
        assert server.stopped == 1

    def test_프로필_이름을_요구하지_않는다(self, tmp_path: Path) -> None:
        parser = SlackCliAgent([WebCommand()]).build_parser()
        args = parser.parse_args(["web"])
        assert not hasattr(args, "profile") or args.profile is None

    def test_포트를_지정할_수_있다(self, tmp_path: Path) -> None:
        received: list[int] = []

        def factory(dirs: object, port: int) -> FakeWebServer:
            received.append(port)
            return FakeWebServer()

        profiles = tmp_path / "profiles"
        write_profile(profiles, tmp_path / "state")
        SlackCliAgent([WebCommand(console_factory=factory)]).run(
            ["web", "--profile-dir", str(profiles), "--port", "9001"], stdout=io.StringIO()
        )
        assert received == [9001]


class Test로그수준:
    """The root logger defaults to WARNING, so log.info is dropped unless configured.
    caplog raises the level, so tests alone cannot catch this."""

    def test_기동하면_INFO_가_출력된다(self, capsys) -> None:
        import logging

        from slack_cli_agent.cli import configure_logging

        root = logging.getLogger()
        before_level, before_handlers = root.level, list(root.handlers)
        try:
            root.handlers.clear()
            configure_logging()
            logging.getLogger("아무모듈").info("정보 한 줄")
            assert root.level <= logging.INFO
            assert root.handlers, "핸들러가 없으면 아무 데도 안 나간다"
        finally:
            root.setLevel(before_level)
            root.handlers[:] = before_handlers
