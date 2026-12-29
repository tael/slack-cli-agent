"""`profile get settings.<name>`: a read-only allowlist of non-secret toggles."""

from __future__ import annotations

import io
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.cli import SlackCliAgent
from slack_cli_agent.config.paths import StatePaths
from slack_cli_agent.config.profile_edit import WRITABLE_SETTINGS
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.config.settings_view import READABLE_SETTINGS
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.reliability.bootrecord import BootRecord, write_boot_record
from slack_cli_agent.reliability.restart import OWNER_TURN_ENV

_EXAMPLE = Path(__file__).resolve().parents[2] / "profiles" / "example.example.json"
_SAVED = datetime(2026, 1, 2, 10, 0, 0, tzinfo=KST)
_LATER = datetime(2026, 1, 2, 11, 0, 0, tzinfo=KST)
_EARLIER = datetime(2026, 1, 2, 9, 0, 0, tzinfo=KST)


@pytest.fixture(autouse=True)
def _outside_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TURN_ID", "BOT_PROFILE", OWNER_TURN_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("slack_cli_agent.core.owner_turn.engine_ancestor", lambda: False)


def _profile(tmp_path: Path, settings: dict[str, Any]) -> Path:
    data = json.loads(_EXAMPLE.read_text(encoding="utf-8"))
    data["name"] = "demo"
    data["primary_engine"]["binary"] = sys.executable
    data["state_dir"] = str(tmp_path / "state")
    data["settings"] = settings
    path = tmp_path / "demo.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, (_SAVED.timestamp(), _SAVED.timestamp()))
    return path


def _boot(tmp_path: Path, role: str, at: datetime) -> None:
    target = StatePaths(tmp_path / "state").boot_record(role)
    target.parent.mkdir(parents=True, exist_ok=True)
    write_boot_record(target, BootRecord(pid=1, started_at=at.timestamp()))


def _run(tmp_path: Path, action: str, *argv: str) -> tuple[int, str]:
    out = io.StringIO()
    where = ["--profile", "demo", "--profile-dir", str(tmp_path)]
    code = SlackCliAgent().run(["profile", action, *where, *argv], out)
    return code, out.getvalue()


class TestAllowlist:
    def test_every_entry_is_a_runtime_setting_whose_default_passes(self) -> None:
        defaults = RuntimeSettings()
        for name, accepts in READABLE_SETTINGS.items():
            assert accepts(getattr(defaults, name)), name

    @pytest.mark.parametrize(("name", "value"), [
        ("fast_ack_min_chars", 12), ("intake_ack", True), ("plan_flow", False),
    ])
    def test_listed_key_is_read_from_the_profile(self, tmp_path: Path, name: str, value: Any) -> None:
        _profile(tmp_path, {name: value})

        code, out = _run(tmp_path, "get", f"settings.{name}")

        assert code == 0
        assert out.splitlines()[0] == json.dumps(value)
        assert "출처 : 프로필" in out

    def test_absent_key_reports_the_default(self, tmp_path: Path) -> None:
        _profile(tmp_path, {})

        code, out = _run(tmp_path, "get", "settings.intake_ack")

        assert code == 0
        assert out.splitlines()[0] == "false"
        assert "출처 : 기본값" in out

    @pytest.mark.parametrize("key", [
        "settings",
        "settings.intake_ack_after_sec.extra",
        "settings.INTAKE_ACK_AFTER_SEC",
        "settings. intake_ack_after_sec",
        "settings.secure_input",
        "settings.action_hooks",
        "settings.payment_guard",
        "settings.claude_oauth_token_file",
        "settings.engine_run_as",
        "settings.tcc_exempt_paths",
        "settings.dev_checkout_dir",
        "settings.retrieval",
        "settings.unknown",
    ])
    def test_unlisted_settings_key_is_rejected(self, tmp_path: Path, key: str) -> None:
        _profile(tmp_path, {})

        code, out = _run(tmp_path, "get", key)

        assert code == 2
        assert "거부된 키" in out

    def test_every_other_runtime_setting_is_rejected(self, tmp_path: Path) -> None:
        _profile(tmp_path, {})
        others = set(RuntimeSettings.__dataclass_fields__) - set(READABLE_SETTINGS)

        for name in others:
            code, _ = _run(tmp_path, "get", f"settings.{name}")

            assert code == 2, name

    @pytest.mark.parametrize(("name", "value"), [
        ("fast_ack_timeout_sec", "/private/thing"), ("intake_ack", "text"), ("fast_ack_min_chars", True),
        ("plan_flow", {"inner": 1}), ("intake_ack_after_sec", "5"),
    ])
    def test_value_of_an_unexpected_shape_is_not_printed(
        self, tmp_path: Path, name: str, value: Any,
    ) -> None:
        _profile(tmp_path, {name: value})

        code, out = _run(tmp_path, "get", f"settings.{name}")

        assert code == 1
        assert "thing" not in out and "text" not in out and "inner" not in out


class TestAppliedState:
    def test_file_saved_before_boot(self, tmp_path: Path) -> None:
        _profile(tmp_path, {"intake_ack_after_sec": 7.25})
        _boot(tmp_path, "worker", _LATER)
        _boot(tmp_path, "ingress", _LATER)

        _, out = _run(tmp_path, "get", "settings.intake_ack_after_sec")

        assert "프로필 파일 수정 시각 : 2026-01-02 10:00:00" in out
        assert "worker 기동 시각 : 2026-01-02 11:00:00" in out
        assert "ingress 기동 시각 : 2026-01-02 11:00:00" in out
        assert "기동 전에 저장" in out

    def test_file_changed_after_one_process_booted(self, tmp_path: Path) -> None:
        _profile(tmp_path, {"intake_ack_after_sec": 7.25})
        _boot(tmp_path, "worker", _LATER)
        _boot(tmp_path, "ingress", _EARLIER)

        _, out = _run(tmp_path, "get", "settings.intake_ack_after_sec")

        assert "기동 뒤에 바뀌" in out

    def test_missing_boot_record_is_stated(self, tmp_path: Path) -> None:
        _profile(tmp_path, {"intake_ack_after_sec": 7.25})

        _, out = _run(tmp_path, "get", "settings.intake_ack_after_sec")

        assert "worker 기동 시각 : 기록 없음" in out
        assert "확인 못 함" in out


class TestStillRestricted:
    def test_only_the_chat_fast_path_is_writable(self) -> None:
        assert {"settings.chat_fast_path"} == WRITABLE_SETTINGS

    @pytest.mark.parametrize("key", [
        *sorted(f"settings.{name}" for name in RuntimeSettings.__dataclass_fields__ if name != "chat_fast_path"),
        "settings", "settings.chat_fast_path.extra", "settings.CHAT_FAST_PATH", "settings. chat_fast_path",
    ])
    def test_set_is_rejected(self, tmp_path: Path, key: str) -> None:
        path = _profile(tmp_path, {})
        before = path.read_text(encoding="utf-8")

        code, out = _run(tmp_path, "set", key, "true")

        assert code == 2
        assert "거부된 키" in out
        assert path.read_text(encoding="utf-8") == before

    def test_set_changes_only_the_chat_fast_path(self, tmp_path: Path) -> None:
        path = _profile(tmp_path, {"intake_ack_after_sec": 7.25})
        expected = json.loads(path.read_text(encoding="utf-8"))
        expected["settings"]["chat_fast_path"] = True

        code, _ = _run(tmp_path, "set", "settings.chat_fast_path", "true")

        assert code == 0
        assert json.loads(path.read_text(encoding="utf-8")) == expected

    @pytest.mark.parametrize("value", ["1", '"true"', "null", '{"inner": true}'])
    def test_chat_fast_path_takes_only_a_boolean(self, tmp_path: Path, value: str) -> None:
        path = _profile(tmp_path, {})
        before = path.read_text(encoding="utf-8")

        code, _ = _run(tmp_path, "set", "settings.chat_fast_path", value)

        assert code == 1
        assert path.read_text(encoding="utf-8") == before

    def test_there_is_no_unset_action(self, tmp_path: Path) -> None:
        _profile(tmp_path, {})

        with pytest.raises(SystemExit):
            _run(tmp_path, "unset", "settings.intake_ack_after_sec")

    def test_keyed_get_passes_on_non_owner_turn_while_summary_and_set_stay_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _profile(tmp_path, {"intake_ack_after_sec": 7.25})
        monkeypatch.setenv("TURN_ID", "turn-1")

        get_code, get_out = _run(tmp_path, "get", "settings.intake_ack_after_sec")
        assert get_code == 0
        assert "7.25" in get_out

        sum_code, sum_out = _run(tmp_path, "get")
        assert sum_code == 2
        assert "7.25" not in sum_out

        set_code, _ = _run(tmp_path, "set", "primary_engine.model", '"m"')
        assert set_code == 2
