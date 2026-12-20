from __future__ import annotations

import argparse
import importlib
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_preflight_parity import make_profile

from slack_cli_agent.cli import SecureInputCommand, SecureRevealCommand
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.preflight.check import PreflightContext
from slack_cli_agent.preflight.integration_checks import KeychainBackendCheck
from slack_cli_agent.slack import credentials
from slack_cli_agent.slack import keychain_backend as kb
from slack_cli_agent.slack import secure_input as si

VALUE = "dummy-value"
KB = "slack_cli_agent.slack.keychain_backend"


def _done(code: int = 0, out: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=code, stdout=out, stderr="")


def _linux(monkeypatch: pytest.MonkeyPatch, *, tool: bool, package: bool) -> None:
    monkeypatch.setattr(f"{KB}.sys.platform", "linux")
    monkeypatch.setattr(f"{KB}.shutil.which", lambda name: "/usr/bin/secret-tool" if tool else None)

    real_import = importlib.import_module

    def fake_import(name: str, *a: Any) -> Any:
        if name != "secretstorage":
            return real_import(name, *a)
        if package:
            return object()
        raise ImportError(name)

    monkeypatch.setattr(f"{KB}.importlib.import_module", fake_import)


def test_backend_kind_per_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(f"{KB}.sys.platform", "darwin")
    assert kb.backend_kind() == "security"
    _linux(monkeypatch, tool=True, package=True)
    assert kb.backend_kind() == "secret-tool"
    _linux(monkeypatch, tool=False, package=True)
    assert kb.backend_kind() == "secretstorage"
    _linux(monkeypatch, tool=False, package=False)
    assert kb.backend_kind() is None
    monkeypatch.setattr(f"{KB}.sys.platform", "win32")
    assert kb.backend_kind() is None


def test_require_backend_refuses_with_a_clear_message(monkeypatch: pytest.MonkeyPatch) -> None:
    _linux(monkeypatch, tool=False, package=False)
    with pytest.raises(kb.KeychainUnavailable, match="secret-tool"):
        kb.require_backend()


def test_secret_tool_store_sends_the_value_on_stdin_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _linux(monkeypatch, tool=True, package=False)
    seen: list[tuple[list[str], Any]] = []

    def fake_run(args: list[str], value: str | None = None) -> Any:
        seen.append((["secret-tool", *args], value))
        return _done()

    monkeypatch.setattr(kb, "_run_tool", fake_run)
    si.save_to_keychain("login", VALUE, "bot")
    cmd, stdin = seen[0]
    assert cmd[:2] == ["secret-tool", "store"] and "bot/login" in cmd
    assert stdin == VALUE and all(VALUE not in part for part in cmd)


def test_secret_tool_lookup_and_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    _linux(monkeypatch, tool=True, package=False)
    seen: list[list[str]] = []

    def fake_run(args: list[str], value: str | None = None) -> Any:
        seen.append(["secret-tool", *args])
        return _done(0, VALUE + "\n")

    monkeypatch.setattr(kb, "_run_tool", fake_run)
    assert si.read_from_keychain("login", "bot") == VALUE
    si.delete_from_keychain("login", "bot")
    assert seen[0][:2] == ["secret-tool", "lookup"]
    assert seen[1][:2] == ["secret-tool", "clear"]


def test_secret_tool_failure_is_a_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _linux(monkeypatch, tool=True, package=False)
    monkeypatch.setattr(kb, "_run_tool", lambda args, value=None: _done(1))
    with pytest.raises(RuntimeError):
        si.read_from_keychain("login", "bot")


def test_no_backend_blocks_save_read_and_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    _linux(monkeypatch, tool=False, package=False)
    with pytest.raises(kb.KeychainUnavailable):
        si.save_to_keychain("login", VALUE)
    with pytest.raises(kb.KeychainUnavailable):
        si.read_from_keychain("login")
    with pytest.raises(kb.KeychainUnavailable):
        si.delete_from_keychain("login")


def test_credentials_reader_is_empty_without_backend_and_uses_secret_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _linux(monkeypatch, tool=False, package=False)
    assert credentials.read_keychain_item("svc", "xoxc") == ""
    _linux(monkeypatch, tool=True, package=False)
    monkeypatch.setattr(kb, "_run_tool", lambda args, value=None: _done(0, VALUE + "\n"))
    assert credentials.read_keychain_item("svc", "xoxc") == VALUE


def test_macos_keeps_the_security_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(f"{KB}.sys.platform", "darwin")
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> Any:
        seen.append(cmd)
        return _done(0, VALUE)

    monkeypatch.setattr("slack_cli_agent.slack.credentials.subprocess.run", fake_run)
    assert credentials.read_keychain_item("svc", "xoxc") == VALUE
    assert seen[0][0] == "/usr/bin/security"


@pytest.mark.parametrize("command", [SecureInputCommand, SecureRevealCommand])
def test_cli_refuses_before_any_slack_call_without_backend(
    command: type, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _linux(monkeypatch, tool=False, package=False)
    monkeypatch.setattr(
        "slack_cli_agent.cli.web_client",
        lambda token: pytest.fail("버튼 게시 전에 거부해야 한다"),
    )
    profile = make_profile(tmp_path, settings={"secure_input": True})
    parser = argparse.ArgumentParser()
    cmd = command()
    cmd.add_command_arguments(parser)
    argv = ["login", "--what", "w", "--why", "y"] if command is SecureInputCommand else ["login"]
    with pytest.raises(ConfigError, match="키체인 백엔드"):
        cmd.execute_with_profile(profile, parser.parse_args(argv), io.StringIO())


def test_preflight_warns_only_when_secure_input_is_on_and_backend_is_missing(
    tmp_path: Path,
) -> None:
    on = PreflightContext(profile=make_profile(tmp_path, settings={"secure_input": True}))
    off = PreflightContext(profile=make_profile(tmp_path))
    missing = KeychainBackendCheck(backend=lambda: None)
    present = KeychainBackendCheck(backend=lambda: "secret-tool")
    bad = missing.run(on)
    assert not bad.ok and not bad.fatal and "키체인 백엔드" in bad.detail
    assert missing.run(off).ok
    assert present.run(on).ok
