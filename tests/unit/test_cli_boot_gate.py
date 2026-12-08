"""Gate a long-running command must pass before boot.

A config error leaves the check result and exits 78 (EX_CONFIG); run.sh sees
that code and writes a block marker, and the plist PathState stops relaunching.

Absence of side effects cannot prove "did not boot"; count calls at the boot boundary.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
from pathlib import Path
from typing import TextIO

import pytest
from preflight_support import 고정_suite

from slack_cli_agent.cli import (
    BLOCKED_EXIT,
    IngressCommand,
    PreflightGatedServiceCommand,
    SlackCliAgent,
    WorkerCommand,
)
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core import source_state
from slack_cli_agent.core.errors import SlackError

REPO = Path(__file__).resolve().parents[2]


class 기록하는명령(PreflightGatedServiceCommand):
    name = "기록"

    def __init__(self, *, bootable: bool, 반환: int = 0) -> None:
        super().__init__(preflight_suite_factory=lambda: 고정_suite(bootable=bootable))
        self.호출 = 0
        self._반환 = 반환

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        pass

    def run_service(self, profile: Profile, args: argparse.Namespace, stdout: TextIO) -> int:
        self.호출 += 1
        return self._반환


def _프로필(tmp_path: Path) -> Path:
    profiles = tmp_path / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "example.json").write_text(
        json.dumps(
            {
                "name": "example",
                "primary_engine": {"type": "claude", "binary": "python3", "model": "m"},
                "owner_user_id": "U1",
                "troubleshoot_channel": "C1",
                "state_dir": str(tmp_path / "state"),
            }
        ),
        encoding="utf-8",
    )
    return profiles


def _돌린다(command: 기록하는명령, profiles: Path) -> tuple[int, str]:
    out = io.StringIO()
    code = SlackCliAgent([command]).run(
        ["기록", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
    )
    return code, out.getvalue()


class Test점검이_막으면:
    def test_78_로_끝난다(self, tmp_path: Path) -> None:
        code, _ = _돌린다(기록하는명령(bootable=False), _프로필(tmp_path))
        assert code == BLOCKED_EXIT == 78

    def test_본체를_한_번도_부르지_않는다(self, tmp_path: Path) -> None:
        명령 = 기록하는명령(bootable=False)
        _돌린다(명령, _프로필(tmp_path))
        assert 명령.호출 == 0

    def test_왜_막혔는지_출력한다(self, tmp_path: Path) -> None:
        """차단만 하고 사유를 안 내면 로그에 아무것도 안 남아 원인을 못 찾는다."""
        _, 나온것 = _돌린다(기록하는명령(bootable=False), _프로필(tmp_path))
        assert "기동 불가" in 나온것
        assert "고정" in 나온것


class Test점검을_통과하면:
    def test_본체를_한_번_부른다(self, tmp_path: Path) -> None:
        명령 = 기록하는명령(bootable=True)
        code, _ = _돌린다(명령, _프로필(tmp_path))
        assert 명령.호출 == 1
        assert code == 0

    def test_본체의_종료코드를_그대로_돌려준다(self, tmp_path: Path) -> None:
        """게이트가 0 으로 덮으면 토큰 없음(2) 같은 기동 실패가 성공으로 읽힌다."""
        code, _ = _돌린다(기록하는명령(bootable=True, 반환=2), _프로필(tmp_path))
        assert code == 2

    def test_통과도_출력한다(self, tmp_path: Path) -> None:
        """성공 경로가 조용하면 실패 로그 하나가 그 뒤 구간 전체로 읽힌다."""
        _, 나온것 = _돌린다(기록하는명령(bootable=True), _프로필(tmp_path))
        assert "기동 가능" in 나온것

    def test_기동_커밋을_기록한다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without the boot commit there is no telling that the tree moved under a
        running process."""
        # A git archive export has no .git, so the real head is empty there.
        monkeypatch.setattr(source_state, "_boot_commit", None)
        monkeypatch.setattr(source_state, "head_commit", lambda root: "a" * 40)
        _돌린다(기록하는명령(bootable=True), _프로필(tmp_path))

        assert source_state.boot_commit() == "a" * 40

    def test_점검이_막으면_기동_커밋을_기록하지_않는다(self, tmp_path: Path) -> None:
        source_state.forget_boot_commit()
        _돌린다(기록하는명령(bootable=False), _프로필(tmp_path))

        assert source_state.boot_commit() == ""


class Test상시_기동_명령이_게이트를_거친다:
    """게이트를 만든 것과 그것을 기동 경로에 연결한 것은 다르다."""

    @pytest.mark.parametrize("클래스", [WorkerCommand, IngressCommand])
    def test_게이트_기반_클래스를_상속한다(self, 클래스: type) -> None:
        assert issubclass(클래스, PreflightGatedServiceCommand)

    @pytest.mark.parametrize("이름", ["worker", "ingress"])
    def test_점검이_막으면_application_을_만들지_않는다(self, tmp_path: Path, 이름: str) -> None:
        만든횟수 = 0

        def factory(profile, resolver):
            nonlocal 만든횟수
            만든횟수 += 1
            raise AssertionError("기동이 막혔는데 application 을 만들었다")

        클래스 = WorkerCommand if 이름 == "worker" else IngressCommand
        명령 = 클래스(
            application_factory=factory,
            preflight_suite_factory=lambda: 고정_suite(bootable=False),
        )
        out = io.StringIO()
        code = SlackCliAgent([명령]).run(
            [이름, "--profile", "example", "--profile-dir", str(_프로필(tmp_path))], stdout=out
        )
        assert code == BLOCKED_EXIT
        assert 만든횟수 == 0


class Test종료코드가_wrapper_와_같다:
    def test_템플릿의_BLOCKED_EXIT_와_일치한다(self) -> None:
        """두 자리에 따로 박힌 78 은 한쪽만 고치면 조용히 어긋난다.
        어긋나면 게이트가 막아도 표식이 안 생겨 재기동이 계속된다."""
        본문 = (REPO / "tools" / "templates" / "run.sh").read_text(encoding="utf-8")
        줄 = [line for line in 본문.splitlines() if line.startswith("BLOCKED_EXIT=")]
        assert 줄 == [f"BLOCKED_EXIT={BLOCKED_EXIT}"], 줄


class Test점검과_토큰이_같이_없으면:
    """게이트가 토큰 검사보다 먼저 돈다. 둘 다 잘못됐을 때 어느 쪽을 내는지는
    정책이므로 시험에 적어 둔다 - 78 은 차단 표식을 남기고 2 는 남기지 않아
    복구 절차가 달라진다 (코덱스 리뷰).
    """

    def _프로필_토큰없이(self, tmp_path: Path) -> Path:
        return _프로필(tmp_path)

    def test_설정_오류를_먼저_낸다(self, tmp_path: Path) -> None:
        명령 = IngressCommand(
            application_factory=lambda profile, resolver: pytest.fail("기동이 막혀야 한다"),
            preflight_suite_factory=lambda: 고정_suite(bootable=False),
        )
        out = io.StringIO()
        code = SlackCliAgent([명령]).run(
            ["ingress", "--profile", "example", "--profile-dir", str(_프로필(tmp_path))],
            stdout=out,
        )
        assert code == BLOCKED_EXIT
        # 토큰 안내가 아니라 점검 결과가 나와야 한다. 둘을 같이 내면 어느
        # 것을 먼저 고쳐야 하는지가 흐려진다.
        assert "기동 불가" in out.getvalue()
        assert "앱 토큰이 없다" not in out.getvalue()

    def test_점검을_통과해도_토큰_누락은_차단이다(self, tmp_path: Path) -> None:
        """A missing token blocks: it never appears on its own, so relaunching would loop forever.

        The marker is cleared with tools/unblock.sh."""
        명령 = IngressCommand(
            application_factory=lambda profile, resolver: pytest.fail("토큰 없이 기동했다"),
            preflight_suite_factory=lambda: 고정_suite(bootable=True),
        )
        out = io.StringIO()
        code = SlackCliAgent([명령]).run(
            ["ingress", "--profile", "example", "--profile-dir", str(_프로필(tmp_path))],
            stdout=out,
        )
        assert code == BLOCKED_EXIT
        assert "앱 토큰이 없다" in out.getvalue()


class Test실제_점검으로도_막는다:
    """위 시험들은 전부 대역 suite 를 주입한다. 그러면 게이트가 진짜 검사
    목록과 연결됐는지는 아무도 안 본다 - 기본값을 PreflightSuite 가 아닌
    것으로 바꿔도 통과한다.
    """

    def test_기본_suite_로_돌면_작업_자리_없음이_막는다(self, tmp_path: Path) -> None:
        profiles = _프로필(tmp_path)  # work_root 를 안 만든다
        명령 = WorkerCommand(
            application_factory=lambda profile, resolver: pytest.fail("기동이 막혀야 한다")
        )
        out = io.StringIO()
        code = SlackCliAgent([명령]).run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert code == BLOCKED_EXIT
        assert "workdir" in out.getvalue()


class Test결과가_로그에_실제로_닿는다:
    """Under launchd stdout is a block-buffered file; if the process stays alive
    the buffer is never flushed and a passing check result never reaches the log.
    """

    class 기록하는출력(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.flush_횟수 = 0

        def flush(self) -> None:
            self.flush_횟수 += 1
            super().flush()

    def _돌린다(self, tmp_path: Path, *, bootable: bool) -> 기록하는출력:
        out = self.기록하는출력()
        SlackCliAgent([기록하는명령(bootable=bootable)]).run(
            ["기록", "--profile", "example", "--profile-dir", str(_프로필(tmp_path))], stdout=out
        )
        return out

    def test_통과해도_비운다(self, tmp_path: Path) -> None:
        assert self._돌린다(tmp_path, bootable=True).flush_횟수 >= 1

    def test_막을_때도_비운다(self, tmp_path: Path) -> None:
        """차단은 곧 프로세스 종료라 대개 비워지지만, 종료 경로가 바뀌어도
        사유가 남아야 한다."""
        assert self._돌린다(tmp_path, bootable=False).flush_횟수 >= 1


class Test설정_오류는_차단_코드로_끝낸다:
    """A config error is not fixed by relaunching; any code other than 78 leaves no marker and loops forever."""

    def test_프로필을_못_찾으면_차단_코드다(self, tmp_path: Path) -> None:
        out = io.StringIO()
        code = SlackCliAgent().run(
            ["preflight", "--profile", "없는프로필", "--profile-dir", str(tmp_path)], stdout=out
        )
        assert code == BLOCKED_EXIT
        assert "없는프로필" in out.getvalue()

    def test_프로필_값이_빠져도_차단_코드다(self, tmp_path: Path) -> None:
        (tmp_path / "봇.json").write_text(
            json.dumps({"name": "봇", "primary_engine": {"type": "claude", "binary": "/bin/echo"}}),
            encoding="utf-8",
        )
        out = io.StringIO()
        code = SlackCliAgent().run(
            ["preflight", "--profile", "봇", "--profile-dir", str(tmp_path)], stdout=out
        )
        assert code == BLOCKED_EXIT

    def test_설정이_아닌_실패는_그대로_2다(self, tmp_path: Path) -> None:
        """슬랙이 잠깐 안 되는 것은 재기동으로 풀린다. 그것까지 차단하면 봇이 안 뜬다."""

        class 슬랙이막힌명령(PreflightGatedServiceCommand):
            name = "슬랙막힘"

            def __init__(self) -> None:
                super().__init__(preflight_suite_factory=lambda: 고정_suite(bootable=True))

            def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
                pass

            def run_service(
                self, profile: Profile, args: argparse.Namespace, stdout: TextIO
            ) -> int:
                raise SlackError("슬랙 응답 없음")

        profiles = tmp_path / "profiles"
        profiles.mkdir(parents=True)
        (profiles / "example.json").write_text(
            json.dumps(
                {
                    "name": "example",
                    "state_dir": str(tmp_path / "state"),
                    "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
                }
            ),
            encoding="utf-8",
        )
        code = SlackCliAgent([슬랙이막힌명령()]).run(
            ["슬랙막힘", "--profile", "example", "--profile-dir", str(profiles)],
            stdout=io.StringIO(),
        )
        assert code == 2


class Test자격은_게이트에서_확인한다:
    """Missing credentials are blocked before boot.

    Without a bot token the worker assembles fine and fails only per request,
    so launchd sees a normal boot and the bot idles uselessly.
    """

    def _프로필(self, tmp_path: Path) -> Path:
        profiles = tmp_path / "profiles"
        profiles.mkdir(parents=True)
        (profiles / "example.json").write_text(
            json.dumps(
                {
                    "name": "example",
                    "state_dir": str(tmp_path / "state"),
                    "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
                }
            ),
            encoding="utf-8",
        )
        return profiles

    def test_워커는_봇_토큰이_없으면_차단_코드로_끝낸다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
        불렀나: list[str] = []
        명령 = WorkerCommand(
            application_factory=lambda profile, resolver: 불렀나.append("조립"),
            preflight_suite_factory=lambda: 고정_suite(bootable=True),
            signal_register=lambda *args: None,
        )
        out = io.StringIO()
        code = SlackCliAgent([명령]).run(
            ["worker", "--profile", "example", "--profile-dir", str(self._프로필(tmp_path))],
            stdout=out,
        )
        assert code == BLOCKED_EXIT, out.getvalue()
        assert 불렀나 == [], "토큰이 없으면 조립까지 가면 안 된다"
        assert "봇 토큰" in out.getvalue()

    def test_접수기는_앱_토큰이_없으면_차단_코드로_끝낸다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-있음")
        불렀나: list[str] = []
        명령 = IngressCommand(
            application_factory=lambda profile, resolver: 불렀나.append("조립"),
            preflight_suite_factory=lambda: 고정_suite(bootable=True),
        )
        out = io.StringIO()
        code = SlackCliAgent([명령]).run(
            ["ingress", "--profile", "example", "--profile-dir", str(self._프로필(tmp_path))],
            stdout=out,
        )
        assert code == BLOCKED_EXIT, out.getvalue()
        assert 불렀나 == []

    def test_자격이_다_있으면_조립까지_간다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """막는 것만 시험하면 항상 막는 구현도 통과한다."""
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-있음")
        조립했다: list[str] = []

        def factory(profile: Profile, resolver: object) -> object:
            조립했다.append("조립")
            raise KeyboardInterrupt

        명령 = WorkerCommand(
            application_factory=factory,
            preflight_suite_factory=lambda: 고정_suite(bootable=True),
            signal_register=lambda *args: None,
        )
        with pytest.raises(KeyboardInterrupt):
            SlackCliAgent([명령]).run(
                [
                    "worker", "--profile", "example",
                    "--profile-dir", str(self._프로필(tmp_path)),
                ],
                stdout=io.StringIO(),
            )
        assert 조립했다 == ["조립"]


class Test기동_때_신원을_먼저_확정한다:
    def _돌린다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, known: bool) -> list[str]:
        monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
        순서: list[str] = []

        class 신원:
            @property
            def known(self) -> bool:
                순서.append("신원 확인")
                return known

        class 게이트웨이:
            def start(self, token: str) -> None:
                순서.append("게이트웨이 시작")

        class 접수:
            def register(self, gateway: object) -> None:
                순서.append("접수 등록")

        class 서비스:
            def __enter__(self) -> None:
                return None

            def __exit__(self, *exc: object) -> None:
                return None

        class 앱:
            identity = 신원()

            def gateway(self) -> 게이트웨이:
                return 게이트웨이()

            def ingress(self) -> 접수:
                return 접수()

            def connection_watch(self) -> None:
                return None

            def ingress_services(self, restart: object) -> 서비스:
                return 서비스()

            def self_restarter(self) -> None:
                return None

            def close(self) -> None:
                return None

        명령 = IngressCommand(
            application_factory=lambda profile, resolver: 앱(),  # type: ignore[arg-type,return-value]
            preflight_suite_factory=lambda: 고정_suite(bootable=True),
        )
        code = SlackCliAgent([명령]).run(
            ["ingress", "--profile", "example", "--profile-dir", str(_프로필(tmp_path))],
            stdout=io.StringIO(),
        )
        assert code == 0
        return 순서

    def test_접수_등록보다_먼저_신원을_확인한다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        순서 = self._돌린다(tmp_path, monkeypatch, known=True)
        assert 순서 == ["신원 확인", "접수 등록", "게이트웨이 시작"]

    def test_확정하지_못해도_기동하고_경고한다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            순서 = self._돌린다(tmp_path, monkeypatch, known=False)
        assert 순서[-1] == "게이트웨이 시작"
        assert "봇 신원을 기동 때 확정하지 못했다" in caplog.text
