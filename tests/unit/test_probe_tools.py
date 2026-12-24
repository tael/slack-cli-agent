"""Probe tools find profiles in the repository and in the installed profile directory."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.config.profile import Profile

TOOLS = Path(__file__).resolve().parents[2] / "tools"
sys.path.insert(0, str(TOOLS))

import probe_profiles  # noqa: E402


def _load(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, TOOLS / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


canary = _load("flag_canary", "flag-canary.py")
channel_probe = _load("test_channel_probe_tool", "test-channel-probe.py")


def _write(directory: Path, name: str, data: dict[str, Any]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class TestProfileLookup:
    def test_installed_directory_is_searched(self, tmp_path: Path) -> None:
        dirs = probe_profiles.profile_dirs(tmp_path / "repo", tmp_path / "installed")
        _write(tmp_path / "installed", "bot", {"troubleshoot_channel": "C1"})
        assert probe_profiles.profile_dict("bot", dirs) == {"troubleshoot_channel": "C1"}

    def test_repository_profile_wins_when_both_exist(self, tmp_path: Path) -> None:
        dirs = probe_profiles.profile_dirs(tmp_path / "repo", tmp_path / "installed")
        _write(tmp_path / "repo" / "profiles", "bot", {"where": "repo"})
        _write(tmp_path / "installed", "bot", {"where": "installed"})
        assert probe_profiles.profile_dict("bot", dirs) == {"where": "repo"}

    def test_missing_profile_is_empty(self, tmp_path: Path) -> None:
        dirs = probe_profiles.profile_dirs(tmp_path / "repo", tmp_path / "installed")
        assert probe_profiles.profile_dict("bot", dirs) == {}
        assert probe_profiles.profile_path("bot", dirs) is None

    def test_name_with_a_path_is_rejected(self, tmp_path: Path) -> None:
        assert probe_profiles.profile_path("../x", [tmp_path]) is None

    def test_names_skip_examples_and_merge_both_directories(self, tmp_path: Path) -> None:
        dirs = probe_profiles.profile_dirs(tmp_path / "repo", tmp_path / "installed")
        _write(tmp_path / "repo" / "profiles", "example.example", {})
        _write(tmp_path / "repo" / "profiles", "a", {})
        _write(tmp_path / "installed", "b", {})
        assert probe_profiles.profile_names(dirs) == ["a", "b"]

    def test_default_dirs_include_the_installed_write_dir(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        monkeypatch.setenv("SLACK_CLI_AGENT_PROFILE_DIR", str(tmp_path / "chosen"))
        assert probe_profiles.profile_dirs()[-1] == tmp_path / "chosen"

    def test_channel_probe_reads_an_installed_profile(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("SLACK_CLI_AGENT_PROFILE_DIR", str(tmp_path))
        _write(tmp_path, "zz-installed-bot", {"troubleshoot_channel": "C9"})
        assert channel_probe._profile("zz-installed-bot") == {"troubleshoot_channel": "C9"}


class TestAssignment:
    def test_value_keeps_its_json_type(self) -> None:
        assert canary.parse_assignment("greeting_fast_path=true") == ("greeting_fast_path", True)
        assert canary.parse_assignment('k={"a": 1}') == ("k", {"a": 1})

    @pytest.mark.parametrize("bad", ["novalue", "=1", "k=notjson"])
    def test_rejects_malformed_input(self, bad: str) -> None:
        with pytest.raises(ValueError):
            canary.parse_assignment(bad)

    def test_setting_is_added_beside_the_others_and_indent_is_kept(self) -> None:
        text = json.dumps({"a": 1, "settings": {"x": 1}}, indent=4)
        out = json.loads(canary.with_setting(text, "greeting_fast_path", True))
        assert out == {"a": 1, "settings": {"x": 1, "greeting_fast_path": True}}
        assert canary.with_setting(text, "k", 1).splitlines()[1].startswith("    \"")

    def test_missing_settings_object_is_created(self) -> None:
        assert json.loads(canary.with_setting("{}", "k", 2)) == {"settings": {"k": 2}}


class _Steps:
    """Records calls; `restarts` and `probes` give the result of each call in order."""

    def __init__(self, profile_file: Path, restarts: list[bool], probes: list[bool]) -> None:
        self.profile_file = profile_file
        self.restarts = list(restarts)
        self.probes = list(probes)
        self.profile_at_restart: list[str] = []
        self.probe_calls = 0

    def restart(self) -> Any:
        self.profile_at_restart.append(self.profile_file.read_text(encoding="utf-8"))
        return canary.StepResult(self.restarts.pop(0), "r")

    def probe(self) -> Any:
        self.probe_calls += 1
        ok = self.probes.pop(0)
        if ok is None:
            raise RuntimeError("boom")
        return canary.StepResult(ok, "p")


def _run(tmp_path: Path, restarts: list[bool], probes: list[Any]) -> tuple[int, _Steps, str, list[str]]:
    path = tmp_path / "bot.json"
    original = json.dumps({"owner_user_id": "U1", "settings": {}}, indent=2) + "\n"
    path.write_text(original, encoding="utf-8")
    steps = _Steps(path, restarts, probes)
    lines: list[str] = []
    code = canary.run_canary(
        profile_file=path, key="greeting_fast_path", value=True, restart=steps.restart, probe=steps.probe,
        stamp="T", out=lines.append,
    )
    return code, steps, original, lines


class TestCanaryFlow:
    def test_success_keeps_the_new_setting_and_a_backup(self, tmp_path: Path) -> None:
        code, steps, original, _ = _run(tmp_path, [True], [True])
        assert code == 0
        assert json.loads((tmp_path / "bot.json").read_text())["settings"] == {"greeting_fast_path": True}
        assert (tmp_path / "bot.json.bak-T").read_text() == original
        assert steps.probe_calls == 1

    def test_failed_turn_restores_the_profile_and_restarts_again(self, tmp_path: Path) -> None:
        code, steps, original, lines = _run(tmp_path, [True, True], [False])
        assert code == canary.EXIT_FAILED
        assert (tmp_path / "bot.json").read_text() == original
        assert len(steps.profile_at_restart) == 2
        assert json.loads(steps.profile_at_restart[0])["settings"] == {"greeting_fast_path": True}
        assert steps.profile_at_restart[1] == original
        assert any("오너 턴 실패" in line for line in lines)

    def test_exception_in_the_turn_is_a_failure_that_restores(self, tmp_path: Path) -> None:
        code, _, original, lines = _run(tmp_path, [True, True], [None])
        assert code == canary.EXIT_FAILED
        assert (tmp_path / "bot.json").read_text() == original
        assert any("RuntimeError" in line for line in lines)

    def test_unconfirmed_restart_skips_the_turn_and_restores(self, tmp_path: Path) -> None:
        code, steps, original, _ = _run(tmp_path, [False, True], [])
        assert code == canary.EXIT_FAILED
        assert steps.probe_calls == 0
        assert (tmp_path / "bot.json").read_text() == original

    def test_failed_restart_after_restore_is_reported_separately(self, tmp_path: Path) -> None:
        code, _, original, _ = _run(tmp_path, [True, False], [False])
        assert code == canary.EXIT_RESTORE_FAILED
        assert (tmp_path / "bot.json").read_text() == original


class TestRestartServices:
    def _profile(self, tmp_path: Path) -> Profile:
        data = json.loads((TOOLS.parent / "profiles" / "example.example.json").read_text(encoding="utf-8"))
        data["state_dir"] = str(tmp_path / "state")
        return Profile.from_dict(data)

    def test_confirmed_when_both_pid_files_change(self, tmp_path: Path) -> None:
        profile = self._profile(tmp_path)
        (tmp_path / "state").mkdir()
        for role in canary.SERVICE_ROLES:
            profile.paths.pid_file(role).write_text("1\n")
        kicked: list[str] = []

        def kick(label: str) -> bool:
            kicked.append(label)
            profile.paths.pid_file(label.rsplit(".", 1)[1]).write_text("2\n")
            return True

        result = canary.restart_services(profile, kickstart=kick, alive=lambda _pid: True, sleep=lambda _s: None)
        assert result.ok
        assert sorted(kicked) == sorted(f"{profile.launch_label}.{r}" for r in canary.SERVICE_ROLES)

    def test_not_confirmed_when_the_pid_stays_the_same(self, tmp_path: Path) -> None:
        profile = self._profile(tmp_path)
        (tmp_path / "state").mkdir()
        for role in canary.SERVICE_ROLES:
            profile.paths.pid_file(role).write_text("1\n")
        ticks = iter(range(0, 1000, 50))
        result = canary.restart_services(
            profile, kickstart=lambda _l: True, alive=lambda _pid: True, sleep=lambda _s: None,
            now=lambda: float(next(ticks)), wait_sec=100.0,
        )
        assert not result.ok

    def test_kickstart_failure_is_reported(self, tmp_path: Path) -> None:
        profile = self._profile(tmp_path)
        result = canary.restart_services(profile, kickstart=lambda _l: False, alive=lambda _pid: True)
        assert not result.ok


class TestAuditSummary:
    def test_picks_the_row_of_the_probe_turn(self, tmp_path: Path) -> None:
        log = tmp_path / "audit.jsonl"
        rows = [
            {"message_ts": "1.0", "ok": False, "elapsed": 9},
            {"message_ts": "2.0", "ok": True, "elapsed": 3.5, "model": "m", "other": 1},
        ]
        log.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        assert canary.audit_summary(log, "2.0") == {"ok": True, "elapsed": 3.5, "model": "m"}

    def test_missing_log_gives_empty(self, tmp_path: Path) -> None:
        assert canary.audit_summary(tmp_path / "none", "1") == {}


class TestDryRun:
    def test_changes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        data = json.loads((TOOLS.parent / "profiles" / "example.example.json").read_text(encoding="utf-8"))
        path = _write(tmp_path, "zzbot", data)
        before = path.read_text(encoding="utf-8")
        monkeypatch.setenv("SLACK_CLI_AGENT_PROFILE_DIR", str(tmp_path))
        assert canary.main(["zzbot", "greeting_fast_path=true", "--dry-run"]) == 0
        assert path.read_text(encoding="utf-8") == before
        assert list(tmp_path.glob("*.bak-*")) == []
        assert "[dry-run]" in capsys.readouterr().out

    def test_unknown_bot_is_a_usage_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SLACK_CLI_AGENT_PROFILE_DIR", str(tmp_path))
        assert canary.main(["zznone", "k=1", "--dry-run"]) == canary.EXIT_USAGE
