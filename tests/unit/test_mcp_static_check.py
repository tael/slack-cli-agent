"""The static form of McpServerCheck: reads files and the environment, starts nothing."""

from __future__ import annotations

import stat
import sys
import venv
from pathlib import Path

import pytest

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.preflight.check import CheckResult, PreflightContext
from slack_cli_agent.preflight.checks import McpServerCheck
from slack_cli_agent.preflight.suite import PreflightSuite


def make_profile(tmp_path: Path, mcp_servers: dict) -> Profile:
    return Profile.from_dict(
        {
            "name": "example",
            "primary_engine": {"type": "claude", "binary": str(tmp_path / "claude_bin"), "model": "m"},
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "state_dir": str(tmp_path / "state"),
            "mcp_servers": mcp_servers,
        }
    )


def make_executable(path: Path) -> None:
    path.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def fake_venv(tmp_path: Path, packages: tuple[str, ...]) -> Path:
    site = tmp_path / "venv" / "lib" / "python3.12" / "site-packages"
    for package in packages:
        (site / package).mkdir(parents=True)
    python = tmp_path / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    make_executable(python)
    return python


def real_venv(tmp_path: Path, packages: tuple[str, ...]) -> Path:
    """A venv made by the venv module, whose bin/python is a symlink to the base interpreter."""
    root = tmp_path / "realvenv"
    venv.create(root, with_pip=False, symlinks=True)
    site = next(root.glob("lib/python*/site-packages"))
    for package in packages:
        (site / package).mkdir(parents=True)
    return root / "bin" / "python"


def run_static(profile: Profile) -> CheckResult:
    return McpServerCheck(static_only=True).run(PreflightContext(profile=profile))


def test_never_spawns_a_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def spy(*args: object, **kwargs: object) -> None:
        calls.append("spawn")
        raise AssertionError("no-spawn mode started a process")

    monkeypatch.setattr("subprocess.Popen", spy)
    monkeypatch.setattr("subprocess.run", spy)
    python = fake_venv(tmp_path, ("present_mod",))
    profile = make_profile(
        tmp_path,
        {
            "venv": {"command": str(python), "args": ["-m", "present_mod"]},
            "self": {"command": sys.executable, "args": ["-m", "json"]},
            "gone": {"command": str(tmp_path / "no_such")},
        },
    )
    result = run_static(profile)
    assert calls == []
    assert result.ok is False


def test_reports_a_missing_command(tmp_path: Path) -> None:
    result = run_static(make_profile(tmp_path, {"broken": {"command": str(tmp_path / "no_such")}}))
    assert result.ok is False
    assert "실행 파일 없음" in result.detail


def test_reports_a_module_missing_from_the_venv(tmp_path: Path) -> None:
    python = fake_venv(tmp_path, ("present_mod",))
    profile = make_profile(
        tmp_path,
        {
            "lost": {"command": str(python), "args": ["-m", "absent_mod"]},
            "found": {"command": str(python), "args": ["-m", "present_mod"]},
        },
    )
    result = run_static(profile)
    assert result.ok is False
    assert "lost : 모듈 absent_mod" in result.detail
    assert "found" not in result.detail


def test_finds_a_module_in_a_symlinked_venv(tmp_path: Path) -> None:
    python = real_venv(tmp_path, ("present_mod",))
    assert python.is_symlink()
    profile = make_profile(
        tmp_path, {"ok": {"command": str(python), "args": ["-m", "present_mod"]}}
    )
    assert run_static(profile).ok is True


def test_reports_a_module_missing_from_a_symlinked_venv(tmp_path: Path) -> None:
    python = real_venv(tmp_path, ("present_mod",))
    profile = make_profile(
        tmp_path, {"lost": {"command": str(python), "args": ["-m", "absent_mod"]}}
    )
    result = run_static(profile)
    assert result.ok is False
    assert "absent_mod" in result.detail


def test_reports_a_module_missing_from_the_running_interpreter(tmp_path: Path) -> None:
    profile = make_profile(
        tmp_path, {"lost": {"command": sys.executable, "args": ["-m", "no_such_module_xyz"]}}
    )
    result = run_static(profile)
    assert result.ok is False
    assert "no_such_module_xyz" in result.detail


def test_finds_a_dotted_module_of_the_running_interpreter(tmp_path: Path) -> None:
    profile = make_profile(
        tmp_path, {"ok": {"command": sys.executable, "args": ["-m", "importlib.util"]}}
    )
    assert run_static(profile).ok is True


def test_reports_an_unresolved_env_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NOSPAWN_TEST_TOKEN", raising=False)
    binary = tmp_path / "ok_server"
    make_executable(binary)
    profile = make_profile(
        tmp_path,
        {"tokened": {"command": str(binary), "env": {"TOKEN": "${env:NOSPAWN_TEST_TOKEN}"}}},
    )
    result = run_static(profile)
    assert result.ok is False
    assert "NOSPAWN_TEST_TOKEN" in result.detail


def test_default_mode_does_not_look_for_modules(tmp_path: Path) -> None:
    python = fake_venv(tmp_path, ())
    profile = make_profile(tmp_path, {"lost": {"command": str(python), "args": ["-m", "absent_mod"]}})
    assert McpServerCheck().run(PreflightContext(profile=profile)).ok is True


def test_suite_switches_only_the_mcp_check() -> None:
    suite = PreflightSuite()
    before = [type(check) for check in suite._checks]
    after = [type(check) for check in suite.without_spawning()._checks]
    assert after == before
    assert any(
        isinstance(check, McpServerCheck) and check._static_only for check in suite._checks
    )
