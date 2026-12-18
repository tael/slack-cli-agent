"""Post-deploy canary: one sim turn after a restart onto a new commit, warning on failure."""

from __future__ import annotations

import io
import json
import signal
from pathlib import Path
from typing import Any

import pytest
from test_application import write_profile
from test_supervisor import fake_env

from slack_cli_agent.cli import SlackCliAgent
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.core.failure_notice import failure_notice
from slack_cli_agent.reliability.bootrecord import BootRecord, write_boot_record
from slack_cli_agent.reliability.canary import (
    CanaryRecord,
    CanaryResult,
    canary_due,
    canary_warning,
    classify_canary,
    parse_result_line,
    read_canary_record,
    result_line,
    run_canary_process,
    write_canary_record,
)
from slack_cli_agent.reliability.supervisor import Service

HEAD = "a" * 40
CONFIG_NOTICE = failure_notice(ConfigError("x"), ts="1.0", source_changed=False)
FAILED_NOTICE = failure_notice(RuntimeError("x"), ts="1.0", source_changed=False)
OK_ROW = {"ok": True, "model": "haiku", "plan_prestart_status": "ok"}


class TestClassify:
    def test_passes_with_a_reply_and_an_ok_row(self) -> None:
        result = classify_canary(timed_out=False, reply_texts=["답"], audit_row=OK_ROW, elapsed=3.0)
        assert result.status == "passed"
        assert result.model == "haiku"

    def test_config_error_notice_is_a_bot_exception(self) -> None:
        result = classify_canary(timed_out=False, reply_texts=[CONFIG_NOTICE], audit_row=None, elapsed=1.0)
        assert (result.status, result.kind) == ("failed", "bot_exception")

    def test_generic_failure_notice_is_a_bot_exception(self) -> None:
        result = classify_canary(timed_out=False, reply_texts=[FAILED_NOTICE], audit_row=None, elapsed=1.0)
        assert (result.status, result.kind) == ("failed", "bot_exception")

    def test_failed_row_without_a_model_is_a_bot_exception(self) -> None:
        row = {"ok": False, "model": ""}
        result = classify_canary(timed_out=False, reply_texts=["x"], audit_row=row, elapsed=1.0)
        assert result.kind == "bot_exception"

    def test_failed_row_with_a_model_is_an_engine_failure(self) -> None:
        row = {"ok": False, "model": "haiku"}
        result = classify_canary(timed_out=False, reply_texts=["x"], audit_row=row, elapsed=1.0)
        assert (result.status, result.kind) == ("failed", "engine_failure")

    def test_optional_stage_error_is_degraded(self) -> None:
        row = {**OK_ROW, "plan_prestart_status": "error"}
        result = classify_canary(timed_out=False, reply_texts=["답"], audit_row=row, elapsed=1.0)
        assert (result.status, result.kind) == ("failed", "degraded")

    def test_timeout(self) -> None:
        result = classify_canary(timed_out=True, reply_texts=[], audit_row=None, elapsed=120.0)
        assert result.status == "timeout"

    def test_no_reply_and_no_row_is_a_failure(self) -> None:
        result = classify_canary(timed_out=False, reply_texts=[], audit_row=None, elapsed=1.0)
        assert (result.status, result.kind) == ("failed", "no_reply")

    def test_reply_without_an_audit_row_cannot_be_judged(self) -> None:
        result = classify_canary(timed_out=False, reply_texts=["답"], audit_row=None, elapsed=1.0)
        assert result.status == "unknown"


class TestWarningAndWire:
    def test_passed_and_unknown_give_no_warning(self) -> None:
        assert canary_warning(CanaryResult("passed"), HEAD) == ""
        assert canary_warning(CanaryResult("unknown", detail="x"), HEAD) == ""

    @pytest.mark.parametrize(
        ("result", "needle"),
        [
            (CanaryResult("failed", "bot_exception"), "봇 코드 안에서 실패"),
            (CanaryResult("failed", "engine_failure"), "엔진 장애일 수 있어"),
            (CanaryResult("failed", "degraded"), "선택 단계"),
            (CanaryResult("failed", "no_reply"), "답을 게시하지 않았"),
            (CanaryResult("timeout", elapsed=120.0), "120초 안에 끝나지 않았"),
        ],
    )
    def test_warning_line_names_the_class_and_commit(self, result: CanaryResult, needle: str) -> None:
        line = canary_warning(result, HEAD)
        assert line.startswith("경고 : 배포 뒤 시험 요청")
        assert needle in line and HEAD[:7] in line
        assert "\n" not in line

    def test_result_line_round_trips_and_garbage_is_unknown(self) -> None:
        original = CanaryResult("failed", "degraded", elapsed=2.5, model="haiku", detail="d")
        assert parse_result_line("log noise\n" + result_line(original) + "\n") == original
        assert parse_result_line("no json here").status == "unknown"
        assert parse_result_line("").status == "unknown"


class TestRecord:
    def test_due_only_for_a_head_not_recorded(self, tmp_path: Path) -> None:
        path = tmp_path / "rec.json"
        assert read_canary_record(path) is None
        assert canary_due(None, HEAD)
        write_canary_record(path, CanaryRecord(HEAD, "started", 5.0))
        record = read_canary_record(path)
        assert record == CanaryRecord(HEAD, "started", 5.0)
        assert not canary_due(record, HEAD)
        assert canary_due(record, "b" * 40)
        assert not canary_due(None, "")

    def test_unreadable_record_is_none(self, tmp_path: Path) -> None:
        path = tmp_path / "rec.json"
        path.write_text("{not json", encoding="utf-8")
        assert read_canary_record(path) is None


class FakePopen:
    def __init__(self, out: str = "", *, hang: bool = False) -> None:
        self.out, self.hang = out, hang
        self.pid = 4242
        self.calls = 0

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        self.calls += 1
        if self.hang and self.calls == 1:
            import subprocess

            raise subprocess.TimeoutExpired("x", timeout or 0)
        return self.out, ""


class TestRunProcess:
    def test_parses_the_child_line(self) -> None:
        seen: dict[str, Any] = {}

        def popen(argv: list[str], **kw: Any) -> FakePopen:
            seen.update(argv=argv, **kw)
            return FakePopen(result_line(CanaryResult("passed", model="haiku")))

        result = run_canary_process(["x", "canary"], timeout_sec=30.0, popen=popen)
        assert result.status == "passed"
        assert seen["start_new_session"] is True
        assert seen["stdin"] is not None

    def test_timeout_kills_the_process_group_and_reports_timeout(self) -> None:
        killed: list[tuple[int, int]] = []
        result = run_canary_process(
            ["x"], timeout_sec=5.0, popen=lambda argv, **kw: FakePopen(hang=True),
            killpg=lambda pid, sig: killed.append((pid, sig)),
        )
        assert result.status == "timeout"
        assert killed == [(4242, signal.SIGKILL)]

    def test_unrunnable_is_unknown_not_an_exception(self) -> None:
        def popen(argv: list[str], **kw: Any) -> FakePopen:
            raise OSError("no such file")

        assert run_canary_process(["x"], timeout_sec=5.0, popen=popen).status == "unknown"


class SupEnv(fake_env):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.services = [
            Service(s.label, s.pid_path, root / f"{s.label.rsplit('.', 1)[-1]}.boot.json")
            for s in self.services
        ]
        self.calls: list[str] = []
        self.result = CanaryResult("passed")
        self.record_path = root / "post-deploy-canary.json"
        self.observed_running: list[bool] = []

    def kickstart(self, label: str) -> bool:
        ok = super().kickstart(label)
        service = next(s for s in self.services if s.label == label)
        write_boot_record(
            service.boot_path,  # type: ignore[arg-type]
            BootRecord(pid=self.next_pid, started_at=self.t, head=self.booted_head),
        )
        return ok

    booted_head = HEAD

    def canary(self, head: str) -> CanaryResult:
        self.calls.append(head)
        self.observed_running.append((self.root / "apply-running").exists())
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def sup(self, **kw: Any) -> Any:
        git = lambda argv: HEAD if argv[:1] == ["rev-parse"] else ""  # noqa: E731
        args: dict[str, Any] = {
            "canary": self.canary, "canary_record_path": self.record_path,
            "install_dir": self.root, "git": git, "auto_apply": False,
        }
        args.update(kw)
        return self.supervisor(**args)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SupEnv:
    monkeypatch.setattr(
        "slack_cli_agent.reliability.supervisor.head_and_dirty", lambda git: (HEAD, False)
    )
    return SupEnv(tmp_path)


class TestSupervisorCanary:
    def test_failure_adds_a_warning_to_the_restart_report_and_the_restart_stays_ok(self, env: SupEnv) -> None:
        env.result = CanaryResult("failed", "bot_exception")
        env.marker(age=20)
        assert env.sup().tick() == "restarted"
        assert env.calls == [HEAD]
        assert "재기동 완료" in env.dm[0]
        assert "경고 : 배포 뒤 시험 요청" in env.dm[0] and "봇 코드 안에서 실패" in env.dm[0]
        record = read_canary_record(env.record_path)
        assert record is not None and (record.head, record.status) == (HEAD, "failed")

    def test_pass_adds_no_warning(self, env: SupEnv) -> None:
        env.marker(age=20)
        assert env.sup().tick() == "restarted"
        assert env.calls == [HEAD]
        assert "경고" not in env.dm[0]

    def test_runs_while_the_apply_running_marker_exists(self, env: SupEnv) -> None:
        env.marker(age=20)
        env.sup().tick()
        assert env.observed_running == [True]

    def test_same_commit_restart_does_not_run_again(self, env: SupEnv) -> None:
        env.marker(age=20)
        env.sup().tick()
        env.marker(age=20)
        env.sup().tick()
        assert env.calls == [HEAD]

    def test_started_record_is_written_before_the_run(self, env: SupEnv) -> None:
        seen: list[Any] = []

        def canary(head: str) -> CanaryResult:
            seen.append(read_canary_record(env.record_path))
            return CanaryResult("passed")

        env.canary = canary  # type: ignore[method-assign]
        env.marker(age=20)
        env.sup().tick()
        assert seen[0] is not None and seen[0].status == "started" and seen[0].head == HEAD

    def test_a_raising_canary_does_not_break_the_restart_report(self, env: SupEnv) -> None:
        env.result = RuntimeError("boom")  # type: ignore[assignment]
        env.marker(age=20)
        assert env.sup().tick() == "restarted"
        assert len(env.dm) == 1 and "재기동 완료" in env.dm[0]
        assert not (env.root / "apply-running").exists()

    def test_off_when_no_canary_is_given(self, env: SupEnv) -> None:
        env.marker(age=20)
        assert env.sup(canary=None).tick() == "restarted"
        assert env.calls == []

    def test_skipped_when_a_service_booted_another_commit(self, env: SupEnv) -> None:
        env.booted_head = "c" * 40
        env.marker(age=20)
        env.sup().tick()
        assert env.calls == []

    def test_not_run_when_the_restart_failed(self, env: SupEnv) -> None:
        env.replaced = False
        env.marker(age=20)
        assert env.sup().tick() != "restarted"
        assert env.calls == []

    def test_not_run_when_the_started_record_cannot_be_written(self, env: SupEnv) -> None:
        env.marker(age=20)
        assert env.sup(canary_record_path=env.root / "no-dir" / "rec.json").tick() == "restarted"
        assert env.calls == []

    def test_thread_report_gets_the_warning_too(self, env: SupEnv) -> None:
        env.result = CanaryResult("failed", "degraded")
        threads: list[str] = []
        env.marker(age=20)
        assert env.sup(notify_thread=lambda c, t, text: threads.append(text)).tick() == "restarted"
        assert "경고 : 배포 뒤 시험 요청" in threads[0]


class TestCommand:
    def test_registered(self) -> None:
        assert "canary" in SlackCliAgent().command_names()

    def test_prints_the_result_line_and_exits_by_status(self, tmp_path: Path) -> None:
        from slack_cli_agent.canary_cli import CanaryCommand

        profile = write_profile(tmp_path)
        (tmp_path / "t.json").write_text(
            json.dumps({
                "name": "t", "state_dir": str(tmp_path / "s"), "owner_user_id": "U1",
                "troubleshoot_channel": "C9",
                "primary_engine": {"type": "claude", "binary": str(profile.primary_engine.binary), "model": "big"},
            }),
            encoding="utf-8",
        )
        seen: dict[str, Any] = {}

        def turn(profile: Any, *, sim_dir: Path, timeout_sec: float, channel: str, text: str) -> CanaryResult:
            seen.update(model=profile.primary_engine.model, channel=channel, sim_dir=sim_dir, text=text)
            return CanaryResult("failed", "bot_exception", elapsed=1.0)

        out = io.StringIO()
        code = SlackCliAgent([CanaryCommand(turn=turn)]).run(
            ["canary", "--profile", "t", "--profile-dir", str(tmp_path), "--model", "haiku"], out
        )
        assert code == 1
        assert parse_result_line(out.getvalue()).kind == "bot_exception"
        assert seen["model"] == "haiku" and seen["channel"] == "C9"
        assert seen["sim_dir"].name == "s-canary"
        assert seen["text"]


class TestPinChannelModel:
    def test_channel_model_and_advisor_executor_are_replaced_in_the_sim_copy_only(self, tmp_path: Path) -> None:
        from slack_cli_agent.canary_cli import pin_channel_model

        path = tmp_path / "channels.json"
        path.write_text(json.dumps({
            "C1": {"model": "big", "advisor": {"executor": "big2", "x": 1}, "mode": "default"},
            "C2": {"model": "keep"},
        }), encoding="utf-8")
        pin_channel_model(tmp_path, "C1", "haiku")
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["C1"]["model"] == "haiku"
        assert "executor" not in data["C1"]["advisor"] and data["C1"]["advisor"]["x"] == 1
        assert data["C2"] == {"model": "keep"}

    def test_a_channel_missing_from_the_file_is_left_alone(self, tmp_path: Path) -> None:
        from slack_cli_agent.canary_cli import pin_channel_model

        (tmp_path / "channels.json").write_text(json.dumps({"C2": {"model": "keep"}}), encoding="utf-8")
        pin_channel_model(tmp_path, "C1", "haiku")
        assert json.loads((tmp_path / "channels.json").read_text(encoding="utf-8")) == {"C2": {"model": "keep"}}

    def test_no_file_or_no_model_is_a_no_op(self, tmp_path: Path) -> None:
        from slack_cli_agent.canary_cli import pin_channel_model

        pin_channel_model(tmp_path, "C1", "haiku")
        assert not (tmp_path / "channels.json").exists()
