from __future__ import annotations

import json
import os
import stat
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.cli import SlackCliAgent
from slack_cli_agent.config.profile_edit import (
    KeyRejected,
    check_key,
    get_value,
    set_value,
    summary,
)
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.reliability.restart import OWNER_TURN_ENV
from slack_cli_agent.storage.atomic_file import mode_of

_EXAMPLE = Path(__file__).resolve().parents[2] / "profiles" / "example.example.json"
_NOW = datetime(2026, 12, 14, 10, 0, 0, tzinfo=KST)


@pytest.fixture(autouse=True)
def _outside_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TURN_ID", "BOT_PROFILE", OWNER_TURN_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("slack_cli_agent.core.owner_turn.engine_ancestor", lambda: False)


@pytest.fixture
def profile_dir(tmp_path: Path) -> Path:
    data = json.loads(_EXAMPLE.read_text(encoding="utf-8"))
    data["name"] = "demo"
    data["primary_engine"]["binary"] = sys.executable
    target = tmp_path / "profiles"
    target.mkdir()
    (target / "demo.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


def _file(profile_dir: Path) -> Path:
    return profile_dir / "demo.json"


def _run(profile_dir: Path, *argv: str) -> tuple[int, str]:
    import io

    out = io.StringIO()
    where = ["--profile", "demo", "--profile-dir", str(profile_dir)]
    code = SlackCliAgent().run(["profile", argv[0], *where, *argv[1:]], out)
    return code, out.getvalue()


def _data(profile_dir: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(_file(profile_dir).read_text(encoding="utf-8"))
    return loaded


class TestKeyRules:
    @pytest.mark.parametrize("key", [
        "primary_engine.options.accounts",
        "fallback_engine.options.sandbox",
        "primary_engine.model",
        "fallback_engine.model",
        "primary_engine.options.nested.deep",
    ])
    def test_allowed_keys(self, key: str) -> None:
        assert check_key(key)

    @pytest.mark.parametrize("key", [
        "primary_engine.options.api_key",
        "primary_engine.options.Token",
        "primary_engine.options.client_secret",
        "primary_engine.options.credentials_file",
        "primary_engine.options.oauth",
        "primary_engine.options.Password",
        "primary_engine.options.secrets.x",
        "primary_engine.binary",
        "primary_engine.options.env",
        "primary_engine.options.settings",
        "primary_engine.options.hooks",
        "primary_engine.options.mcp_servers",
        "primary_engine.options.permission_mode",
        "primary_engine.options.allowed_tools",
        "primary_engine.options.disallowed_tools",
        "primary_engine.options.tool_allowlist",
        "owner_user_id",
        "primary_engine.type",
        "primary_engine.options",
        "primary_engine",
        "primary_engine..model",
        "",
    ])
    def test_rejected_keys(self, key: str) -> None:
        with pytest.raises(KeyRejected):
            check_key(key)


class TestWriteDeniedKeys:
    @pytest.mark.parametrize("key", [
        "fallback_engine.options.sandbox",
        "fallback_engine.options.Sandbox",
        "fallback_engine.options.network",
        "primary_engine.options.NETWORK",
        "fallback_engine.options.nested.sandbox",
        "primary_engine.options.mcp_servers",
        "primary_engine.options.mcp_servers.x.url",
    ])
    def test_set_is_refused_and_file_unchanged(self, profile_dir: Path, key: str) -> None:
        before = _file(profile_dir).read_bytes()
        code, out = _run(profile_dir, "set", key, '"x"')
        assert code == 2
        assert out.strip() == f"거부된 키 : {key}"
        assert _file(profile_dir).read_bytes() == before
        assert not list(profile_dir.glob("demo.json.bak-*"))

    @pytest.mark.parametrize("key", [
        "primary_engine.options.mcp_servers",
        "primary_engine.options.mcp_servers.x.url",
    ])
    def test_get_of_mcp_servers_is_refused(self, profile_dir: Path, key: str) -> None:
        code, _ = _run(profile_dir, "get", key)
        assert code == 2

    @pytest.mark.parametrize("key", ["owner_user_id", "home_dir", "agents", "peer", "model_owner"])
    def test_other_top_level_keys_stay_refused_by_shape(self, key: str) -> None:
        with pytest.raises(KeyRejected):
            check_key(key, write=True)

    def test_accounts_stays_writable(self) -> None:
        assert check_key("primary_engine.options.accounts", write=True)


class TestFileMode:
    @pytest.mark.parametrize("mode", [0o600, 0o640, 0o644])
    def test_set_keeps_mode_of_file_and_backup(self, profile_dir: Path, mode: int) -> None:
        _file(profile_dir).chmod(mode)
        set_value(_file(profile_dir), "primary_engine.options.accounts", '["personal"]', now=_NOW)
        backups = list(profile_dir.glob("demo.json.bak-*"))
        assert len(backups) == 1
        assert stat.S_IMODE(_file(profile_dir).stat().st_mode) == mode
        assert stat.S_IMODE(backups[0].stat().st_mode) == mode

    def test_mode_is_never_world_writable_default(self, profile_dir: Path) -> None:
        _file(profile_dir).chmod(0o600)
        old = os.umask(0)
        try:
            set_value(_file(profile_dir), "fallback_engine.model", '"gpt-x"', now=_NOW)
        finally:
            os.umask(old)
        assert stat.S_IMODE(_file(profile_dir).stat().st_mode) != 0o666

    def test_missing_original_falls_back_to_0600(self, tmp_path: Path) -> None:
        assert mode_of(tmp_path / "absent.json") == 0o600


class TestSetAndGet:
    def test_secret_key_set_and_get_are_refused_with_exit_2(self, profile_dir: Path) -> None:
        before = _file(profile_dir).read_bytes()
        code, out = _run(profile_dir, "set", "primary_engine.options.api_key", '"x"')
        assert code == 2
        assert out.strip() == "거부된 키 : primary_engine.options.api_key"
        code, out = _run(profile_dir, "get", "primary_engine.options.api_key")
        assert code == 2
        assert _file(profile_dir).read_bytes() == before

    def test_privilege_key_is_refused_without_echoing_the_value(self, profile_dir: Path) -> None:
        code, out = _run(profile_dir, "set", "primary_engine.binary", '"/bin/sh"')
        assert code == 2
        assert "/bin/sh" not in out

    def test_value_holding_a_secret_named_key_is_refused(self, profile_dir: Path) -> None:
        code, out = _run(profile_dir, "set", "primary_engine.options.extra", '{"api_key": "x"}')
        assert code == 2
        assert "api_key" in out
        assert "extra" not in _data(profile_dir)["primary_engine"]["options"]

    def test_allowed_key_is_written_with_backup(self, profile_dir: Path) -> None:
        code, out = _run(profile_dir, "set", "primary_engine.options.accounts", '["personal"]')
        assert code == 0
        assert _data(profile_dir)["primary_engine"]["options"]["accounts"] == ["personal"]
        assert "변경 전 : [\"company\", \"personal\"]" in out
        backups = list(profile_dir.glob("demo.json.bak-*"))
        assert len(backups) == 1
        assert str(backups[0]) in out
        code, out = _run(profile_dir, "get", "primary_engine.options.accounts")
        assert (code, out.strip()) == (0, '["personal"]')

    def test_set_and_restore_say_the_change_applies_after_a_restart(self, profile_dir: Path) -> None:
        from slack_cli_agent.profile_cli import RESTART_NOTICE

        code, out = _run(profile_dir, "set", "primary_engine.options.accounts", '["personal"]')
        assert code == 0
        assert RESTART_NOTICE in out
        code, out = _run(profile_dir, "set", "primary_engine.options.accounts", '["personal"]', "--dry-run")
        assert RESTART_NOTICE not in out
        backup = next(profile_dir.glob("demo.json.bak-*")).name
        code, out = _run(profile_dir, "restore", "--backup", backup)
        assert code == 0
        assert RESTART_NOTICE in out

    def test_model_can_be_changed(self, profile_dir: Path) -> None:
        code, _ = _run(profile_dir, "set", "fallback_engine.model", '"gpt-x"')
        assert code == 0
        assert _data(profile_dir)["fallback_engine"]["model"] == "gpt-x"

    def test_summary_lists_type_model_and_visible_options_only(self, profile_dir: Path) -> None:
        text = json.dumps(summary(_file(profile_dir)), ensure_ascii=False)
        assert '"type": "claude"' in text
        assert "primary_engine.options.accounts" in text
        assert "binary" not in text
        code, out = _run(profile_dir, "get")
        assert code == 0
        assert json.loads(out)["fallback_engine"]["type"] == "codex"

    def test_summary_without_fallback_says_absent(self, profile_dir: Path) -> None:
        data = _data(profile_dir)
        del data["fallback_engine"]
        _file(profile_dir).write_text(json.dumps(data), encoding="utf-8")
        assert summary(_file(profile_dir))["fallback_engine"] is None

    def test_missing_value_get_fails_softly(self, profile_dir: Path) -> None:
        code, _ = _run(profile_dir, "get", "primary_engine.options.nothing")
        assert code == 1

    def test_get_does_not_expose_a_dict_holding_a_secret_key(self, profile_dir: Path) -> None:
        data = _data(profile_dir)
        data["primary_engine"]["options"]["box"] = {"api_key": "abc"}
        _file(profile_dir).write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(KeyRejected):
            get_value(_file(profile_dir), "primary_engine.options.box")


class TestRefusalsLeaveFileUntouched:
    def test_bad_json_is_refused(self, profile_dir: Path) -> None:
        before = _file(profile_dir).read_bytes()
        code, _ = _run(profile_dir, "set", "primary_engine.options.accounts", "[oops")
        assert code == 1
        assert _file(profile_dir).read_bytes() == before
        assert not list(profile_dir.glob("*.bak-*"))

    def test_failed_validation_is_refused(self, profile_dir: Path) -> None:
        before = _file(profile_dir).read_bytes()
        code, out = _run(profile_dir, "set", "fallback_engine.model", '""')
        assert code == 1
        assert "model" in out
        assert _file(profile_dir).read_bytes() == before
        assert not list(profile_dir.glob("*.bak-*"))

    def test_dry_run_changes_nothing(self, profile_dir: Path) -> None:
        before = _file(profile_dir).read_bytes()
        code, out = _run(profile_dir, "set", "primary_engine.options.accounts", '["x"]', "--dry-run")
        assert code == 0
        assert '변경 후 : ["x"]' in out
        assert _file(profile_dir).read_bytes() == before
        assert not list(profile_dir.glob("*.bak-*"))
        assert not list(profile_dir.glob("*.tmp"))

    def test_missing_fallback_block_is_not_created(self, profile_dir: Path) -> None:
        data = _data(profile_dir)
        del data["fallback_engine"]
        _file(profile_dir).write_text(json.dumps(data), encoding="utf-8")
        before = _file(profile_dir).read_bytes()
        code, _ = _run(profile_dir, "set", "fallback_engine.model", '"x"')
        assert code == 1
        assert _file(profile_dir).read_bytes() == before


class TestBackupAndRestore:
    def test_same_second_backups_get_a_suffix(self, profile_dir: Path) -> None:
        first = set_value(_file(profile_dir), "primary_engine.options.accounts", '["a"]', now=_NOW)
        second = set_value(_file(profile_dir), "primary_engine.options.accounts", '["b"]', now=_NOW)
        assert first.backup is not None and second.backup is not None
        assert first.backup.name == "demo.json.bak-20261214-100000"
        assert second.backup.name == "demo.json.bak-20261214-100000-2"

    def test_restore_brings_back_old_content_and_backs_up_current(self, profile_dir: Path) -> None:
        original = _file(profile_dir).read_text(encoding="utf-8")
        _run(profile_dir, "set", "primary_engine.options.accounts", '["x"]')
        name = next(profile_dir.glob("demo.json.bak-*")).name
        code, out = _run(profile_dir, "restore", "--backup", name)
        assert code == 0
        assert _file(profile_dir).read_text(encoding="utf-8") == original
        assert len(list(profile_dir.glob("demo.json.bak-*"))) == 2
        assert "복원 직전 백업" in out

    @pytest.mark.parametrize("name", [
        "../demo.json.bak-20261214-100000",
        "sub/demo.json.bak-20261214-100000",
        "/etc/passwd",
        "other.json.bak-20261214-100000",
        "demo.json",
        "demo.json.bak-20261214-100000/..",
    ])
    def test_restore_refuses_names_that_are_not_plain_backups(self, profile_dir: Path, name: str) -> None:
        before = _file(profile_dir).read_bytes()
        code, _ = _run(profile_dir, "restore", "--backup", name)
        assert code == 1
        assert _file(profile_dir).read_bytes() == before

    def test_restore_of_missing_backup_fails(self, profile_dir: Path) -> None:
        code, _ = _run(profile_dir, "restore", "--backup", "demo.json.bak-20200101-000000")
        assert code == 1


class TestLock:
    def test_concurrent_sets_do_not_lose_updates(self, profile_dir: Path) -> None:
        path = _file(profile_dir)
        errors: list[BaseException] = []

        def work(key: str) -> None:
            try:
                set_value(path, f"primary_engine.options.{key}", "1")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(f"opt{i}",)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert not errors
        options = _data(profile_dir)["primary_engine"]["options"]
        assert all(options.get(f"opt{i}") == 1 for i in range(8))
        assert len(list(profile_dir.glob("demo.json.bak-*"))) == 8
        assert (profile_dir / "demo.json.lock").exists()

    def test_set_waits_while_the_lock_is_held(self, profile_dir: Path) -> None:
        from slack_cli_agent.storage.atomic_file import file_lock

        path = _file(profile_dir)
        finished = threading.Event()

        def work() -> None:
            set_value(path, "primary_engine.options.late", "1")
            finished.set()

        with file_lock(path):
            thread = threading.Thread(target=work)
            thread.start()
            assert not finished.wait(0.5)
        thread.join(30)
        assert finished.is_set()


class TestOwnerGate:
    def test_outside_a_turn_is_allowed(self, profile_dir: Path) -> None:
        assert _run(profile_dir, "get")[0] == 0

    def test_non_owner_turn_is_refused(self, profile_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TURN_ID", "C1:1.2")
        monkeypatch.setenv("BOT_PROFILE", "demo")
        before = _file(profile_dir).read_bytes()
        code, _ = _run(profile_dir, "set", "primary_engine.options.accounts", '["x"]')
        assert code == 2
        assert _run(profile_dir, "get")[0] == 2
        assert _file(profile_dir).read_bytes() == before

    def test_forged_marker_with_other_turn_id_is_refused(
        self, profile_dir: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("TURN_ID", "C1:1.2")
        monkeypatch.setenv(OWNER_TURN_ENV, "1")
        assert _run(profile_dir, "get")[0] == 2

    def test_erased_markers_under_an_engine_ancestor_are_refused(
        self, profile_dir: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("slack_cli_agent.core.owner_turn.engine_ancestor", lambda: True)
        assert _run(profile_dir, "get")[0] == 2

    def test_unset_turn_id_inside_an_engine_child_is_still_a_turn(
        self, profile_dir: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("BOT_PROFILE", "demo")
        assert _run(profile_dir, "get")[0] == 2

    def test_owner_turn_is_allowed(self, profile_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TURN_ID", "C1:1.2")
        monkeypatch.setenv(OWNER_TURN_ENV, "C1:1.2")
        monkeypatch.setenv("BOT_PROFILE", "demo")
        code, _ = _run(profile_dir, "set", "primary_engine.options.accounts", '["x"]')
        assert code == 0


def test_unknown_profile_name_fails(profile_dir: Path) -> None:
    import io

    out = io.StringIO()
    code = SlackCliAgent().run(["profile", "get", "--profile", "nope", "--profile-dir", str(profile_dir)], out)
    assert code == 1



class TestReadOnlyFlag:
    def test_get_returns_the_flag_state(self, profile_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = profile_dir / "demo.json"
        monkeypatch.delenv("SCA_GEMINI_WORKER", raising=False)
        assert get_value(path, "SCA_GEMINI_WORKER") is False
        monkeypatch.setenv("SCA_GEMINI_WORKER", "1")
        assert get_value(path, "SCA_GEMINI_WORKER") is True

    def test_set_and_unknown_flags_are_rejected(self, profile_dir: Path) -> None:
        path = profile_dir / "demo.json"
        with pytest.raises(KeyRejected):
            set_value(path, "SCA_GEMINI_WORKER", "true")
        with pytest.raises(KeyRejected):
            get_value(path, "SCA_OTHER_FLAG")


class TestNestedSecretsStayHidden:
    @pytest.fixture
    def nested(self, profile_dir: Path) -> Path:
        data = _data(profile_dir)
        options = data["primary_engine"]["options"]
        options["box"] = [{"token": "fake-hidden", "label": "shown"}]
        options["deep"] = {"items": [[{"password": "fake-hidden"}]]}
        _file(profile_dir).write_text(json.dumps(data), encoding="utf-8")
        return profile_dir

    @pytest.mark.parametrize("key", ["primary_engine.options.box", "primary_engine.options.deep"])
    def test_keyed_get_refuses_nested_secrets(self, nested: Path, key: str) -> None:
        code, out = _run(nested, "get", key)
        assert code == 2
        assert "fake-hidden" not in out

    def test_summary_drops_secret_keys_inside_lists(self, nested: Path) -> None:
        text = json.dumps(summary(_file(nested)))
        assert "fake-hidden" not in text
        assert "shown" in text

    def test_summary_output_is_redacted(self, profile_dir: Path) -> None:
        data = _data(profile_dir)
        data["primary_engine"]["options"]["note"] = "xoxb-" + "0" * 24
        _file(profile_dir).write_text(json.dumps(data), encoding="utf-8")
        code, out = _run(profile_dir, "get")
        assert code == 0
        assert "0" * 24 not in out
