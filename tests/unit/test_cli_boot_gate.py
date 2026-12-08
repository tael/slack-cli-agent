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
from preflight_support import pinned_suite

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


class recording_command(PreflightGatedServiceCommand):
    name = "기록"

    def __init__(self, *, bootable: bool, returned_value: int = 0) -> None:
        super().__init__(preflight_suite_factory=lambda: pinned_suite(bootable=bootable))
        self.call = 0
        self._returned = returned_value

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        pass

    def run_service(self, profile: Profile, args: argparse.Namespace, stdout: TextIO) -> int:
        self.call += 1
        return self._returned


def _profile(tmp_path: Path) -> Path:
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


def _runs(command: recording_command, profiles: Path) -> tuple[int, str]:
    out = io.StringIO()
    code = SlackCliAgent([command]).run(
        ["기록", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
    )
    return code, out.getvalue()


class TestWhenCheckBlocks:
    def test_ends_with_78(self, tmp_path: Path) -> None:
        code, _ = _runs(recording_command(bootable=False), _profile(tmp_path))
        assert code == BLOCKED_EXIT == 78

    def test_never_calls_main(self, tmp_path: Path) -> None:
        command = recording_command(bootable=False)
        _runs(command, _profile(tmp_path))
        assert command.call == 0

    def test_outputs_why_it_was_blocked(self, tmp_path: Path) -> None:
        _, emitted_item = _runs(recording_command(bootable=False), _profile(tmp_path))
        assert "기동 불가" in emitted_item
        assert "고정" in emitted_item


class TestWhenCheckPasses:
    def test_calls_main_once(self, tmp_path: Path) -> None:
        command = recording_command(bootable=True)
        code, _ = _runs(command, _profile(tmp_path))
        assert command.call == 1
        assert code == 0

    def test_returns_main_exit_code_as_is(self, tmp_path: Path) -> None:
        """A gate that overrides with 0 would make startup failures such as a missing token (2) look like success."""
        code, _ = _runs(recording_command(bootable=True, returned_value=2), _profile(tmp_path))
        assert code == 2

    def test_also_outputs_pass(self, tmp_path: Path) -> None:
        _, emitted_item = _runs(recording_command(bootable=True), _profile(tmp_path))
        assert "기동 가능" in emitted_item

    def test_records_startup_commit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without the boot commit there is no telling that the tree moved under a
        running process."""
        # A git archive export has no .git, so the real head is empty there.
        monkeypatch.setattr(source_state, "_boot_commit", None)
        monkeypatch.setattr(source_state, "head_commit", lambda root: "a" * 40)
        _runs(recording_command(bootable=True), _profile(tmp_path))

        assert source_state.boot_commit() == "a" * 40

    def test_when_the_review_blocks_the_start_commit_is_not_recorded(self, tmp_path: Path) -> None:
        source_state.forget_boot_commit()
        _runs(recording_command(bootable=False), _profile(tmp_path))

        assert source_state.boot_commit() == ""


class TestAlwaysOnStartCommandPassesGate:
    @pytest.mark.parametrize("klass", [WorkerCommand, IngressCommand])
    def test_inherits_gate_base_class(self, klass: type) -> None:
        assert issubclass(klass, PreflightGatedServiceCommand)

    @pytest.mark.parametrize("name", ["worker", "ingress"])
    def test_when_the_review_blocks_no_application_is_built(self, tmp_path: Path, name: str) -> None:
        created_times = 0

        def factory(profile, resolver):
            nonlocal created_times
            created_times += 1
            raise AssertionError("기동이 막혔는데 application 을 만들었다")

        klass = WorkerCommand if name == "worker" else IngressCommand
        command = klass(
            application_factory=factory,
            preflight_suite_factory=lambda: pinned_suite(bootable=False),
        )
        out = io.StringIO()
        code = SlackCliAgent([command]).run(
            [name, "--profile", "example", "--profile-dir", str(_profile(tmp_path))], stdout=out
        )
        assert code == BLOCKED_EXIT
        assert created_times == 0


class TestExitCodeMatchesWrapper:
    def test_matches_template_blocked_exit(self) -> None:
        """The 78 is written in two places. If they drift, the gate blocks but no marker is created.

        Restarts would then continue.
        """
        body = (REPO / "tools" / "templates" / "run.sh").read_text(encoding="utf-8")
        line_text = [line for line in body.splitlines() if line.startswith("BLOCKED_EXIT=")]
        assert line_text == [f"BLOCKED_EXIT={BLOCKED_EXIT}"], line_text


class TestWhenBothCheckAndTokenAbsent:
    """The gate runs before the token check. Exit 78 leaves a block marker and 2 does not, so recovery differs."""

    def _profile_without_token(self, tmp_path: Path) -> Path:
        return _profile(tmp_path)

    def test_config_error_is_reported_first(self, tmp_path: Path) -> None:
        command = IngressCommand(
            application_factory=lambda profile, resolver: pytest.fail("기동이 막혀야 한다"),
            preflight_suite_factory=lambda: pinned_suite(bootable=False),
        )
        out = io.StringIO()
        code = SlackCliAgent([command]).run(
            ["ingress", "--profile", "example", "--profile-dir", str(_profile(tmp_path))],
            stdout=out,
        )
        assert code == BLOCKED_EXIT
        # Expect the preflight result, not token guidance; emitting both obscures which to fix first.
        assert "기동 불가" in out.getvalue()
        assert "앱 토큰이 없다" not in out.getvalue()

    def test_a_missing_token_blocks_even_after_passing_the_review(self, tmp_path: Path) -> None:
        """A missing token blocks: it never appears on its own, so relaunching would loop forever.

        The marker is cleared with tools/unblock.sh."""
        command = IngressCommand(
            application_factory=lambda profile, resolver: pytest.fail("토큰 없이 기동했다"),
            preflight_suite_factory=lambda: pinned_suite(bootable=True),
        )
        out = io.StringIO()
        code = SlackCliAgent([command]).run(
            ["ingress", "--profile", "example", "--profile-dir", str(_profile(tmp_path))],
            stdout=out,
        )
        assert code == BLOCKED_EXIT
        assert "앱 토큰이 없다" in out.getvalue()


class TestAlsoBlockedByActualCheck:
    """The other tests inject a fake suite, so swapping the default for a non-PreflightSuite would go unnoticed."""

    def test_running_with_default_suite_blocks_missing_job_slot(self, tmp_path: Path) -> None:
        profiles = _profile(tmp_path)
        command = WorkerCommand(
            application_factory=lambda profile, resolver: pytest.fail("기동이 막혀야 한다")
        )
        out = io.StringIO()
        code = SlackCliAgent([command]).run(
            ["worker", "--profile", "example", "--profile-dir", str(profiles)], stdout=out
        )
        assert code == BLOCKED_EXIT
        assert "workdir" in out.getvalue()


class TestResultActuallyReachesLog:
    """Under launchd stdout is a block-buffered file; if the process stays alive
    the buffer is never flushed and a passing check result never reaches the log.
    """

    class recording_output(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.flush_count = 0

        def flush(self) -> None:
            self.flush_count += 1
            super().flush()

    def _runs(self, tmp_path: Path, *, bootable: bool) -> recording_output:
        out = self.recording_output()
        SlackCliAgent([recording_command(bootable=bootable)]).run(
            ["기록", "--profile", "example", "--profile-dir", str(_profile(tmp_path))], stdout=out
        )
        return out

    def test_clears_even_on_pass(self, tmp_path: Path) -> None:
        assert self._runs(tmp_path, bootable=True).flush_count >= 1

    def test_it_empties_even_when_blocking(self, tmp_path: Path) -> None:
        assert self._runs(tmp_path, bootable=False).flush_count >= 1


class TestSettingsErrorEndsWithBlockCode:
    """A config error is not fixed by relaunching; any code other than 78 leaves no marker and loops forever."""

    def test_blocking_code_when_the_profile_is_not_found(self, tmp_path: Path) -> None:
        out = io.StringIO()
        code = SlackCliAgent().run(
            ["preflight", "--profile", "없는프로필", "--profile-dir", str(tmp_path)], stdout=out
        )
        assert code == BLOCKED_EXIT
        assert "없는프로필" in out.getvalue()

    def test_blocking_code_even_when_profile_values_are_missing(self, tmp_path: Path) -> None:
        (tmp_path / "봇.json").write_text(
            json.dumps({"name": "봇", "primary_engine": {"type": "claude", "binary": "/bin/echo"}}),
            encoding="utf-8",
        )
        out = io.StringIO()
        code = SlackCliAgent().run(
            ["preflight", "--profile", "봇", "--profile-dir", str(tmp_path)], stdout=out
        )
        assert code == BLOCKED_EXIT

    def test_non_config_failure_stays_2(self, tmp_path: Path) -> None:
        """A transient Slack outage is cured by a restart; blocking on it would keep the bot from starting."""

        class slack_blocked_command(PreflightGatedServiceCommand):
            name = "슬랙막힘"

            def __init__(self) -> None:
                super().__init__(preflight_suite_factory=lambda: pinned_suite(bootable=True))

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
        code = SlackCliAgent([slack_blocked_command()]).run(
            ["슬랙막힘", "--profile", "example", "--profile-dir", str(profiles)],
            stdout=io.StringIO(),
        )
        assert code == 2


class TestCredentialsCheckedAtGate:
    """Missing credentials are blocked before boot.

    Without a bot token the worker assembles fine and fails only per request,
    so launchd sees a normal boot and the bot idles uselessly.
    """

    def _profile(self, tmp_path: Path) -> Path:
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

    def test_worker_without_bot_token_ends_with_block_code(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
        was_invoked: list[str] = []
        command = WorkerCommand(
            application_factory=lambda profile, resolver: was_invoked.append("조립"),
            preflight_suite_factory=lambda: pinned_suite(bootable=True),
            signal_register=lambda *args: None,
        )
        out = io.StringIO()
        code = SlackCliAgent([command]).run(
            ["worker", "--profile", "example", "--profile-dir", str(self._profile(tmp_path))],
            stdout=out,
        )
        assert code == BLOCKED_EXIT, out.getvalue()
        assert was_invoked == [], "토큰이 없으면 조립까지 가면 안 된다"
        assert "봇 토큰" in out.getvalue()

    def test_intake_ends_with_a_block_code_when_there_is_no_app_token(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-있음")
        was_invoked: list[str] = []
        command = IngressCommand(
            application_factory=lambda profile, resolver: was_invoked.append("조립"),
            preflight_suite_factory=lambda: pinned_suite(bootable=True),
        )
        out = io.StringIO()
        code = SlackCliAgent([command]).run(
            ["ingress", "--profile", "example", "--profile-dir", str(self._profile(tmp_path))],
            stdout=out,
        )
        assert code == BLOCKED_EXIT, out.getvalue()
        assert was_invoked == []

    def test_reaches_assembly_when_all_credentials_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Testing only the blocking path would pass an implementation that always blocks."""
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-있음")
        assembled: list[str] = []

        def factory(profile: Profile, resolver: object) -> object:
            assembled.append("조립")
            raise KeyboardInterrupt

        command = WorkerCommand(
            application_factory=factory,
            preflight_suite_factory=lambda: pinned_suite(bootable=True),
            signal_register=lambda *args: None,
        )
        with pytest.raises(KeyboardInterrupt):
            SlackCliAgent([command]).run(
                [
                    "worker", "--profile", "example",
                    "--profile-dir", str(self._profile(tmp_path)),
                ],
                stdout=io.StringIO(),
            )
        assert assembled == ["조립"]


class TestIdentityResolvedFirstAtStartup:
    def _runs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, known: bool) -> list[str]:
        monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
        order: list[str] = []

        class FakeIdentity:
            @property
            def known(self) -> bool:
                order.append("신원 확인")
                return known

        class FakeGateway:
            def start(self, token: str) -> None:
                order.append("게이트웨이 시작")

        class intake:
            def register(self, gateway: object) -> None:
                order.append("접수 등록")

        class service:
            def __enter__(self) -> None:
                return None

            def __exit__(self, *exc: object) -> None:
                return None

        class app:
            identity = FakeIdentity()

            def gateway(self) -> FakeGateway:
                return FakeGateway()

            def ingress(self) -> intake:
                return intake()

            def connection_watch(self) -> None:
                return None

            def ingress_services(self, restart: object) -> service:
                return service()

            def self_restarter(self) -> None:
                return None

            def close(self) -> None:
                return None

        command = IngressCommand(
            application_factory=lambda profile, resolver: app(),  # type: ignore[arg-type,return-value]
            preflight_suite_factory=lambda: pinned_suite(bootable=True),
        )
        code = SlackCliAgent([command]).run(
            ["ingress", "--profile", "example", "--profile-dir", str(_profile(tmp_path))],
            stdout=io.StringIO(),
        )
        assert code == 0
        return order

    def test_identity_is_checked_before_intake_registration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        order = self._runs(tmp_path, monkeypatch, known=True)
        assert order == ["신원 확인", "접수 등록", "게이트웨이 시작"]

    def test_starts_and_warns_even_if_it_cannot_be_determined(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            order = self._runs(tmp_path, monkeypatch, known=False)
        assert order[-1] == "게이트웨이 시작"
        assert "봇 신원을 기동 때 확정하지 못했다" in caplog.text
