"""Plan prestart, bot side: the one-shot call, the result file and the stage that starts it."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import stat
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_engine_agents import _request

from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.core.oneshot_claude import OneShotClaude, OneShotResult, claude_executable
from slack_cli_agent.core.pipeline_plan_prestart import PlanStageMixin
from slack_cli_agent.core.plan_prestart import TIMEOUT_SEC, PlanPrestart, parse_outcome, planner_call
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.guard import plan_agent as pa
from slack_cli_agent.guard import plan_prestart as hook
from slack_cli_agent.guard import plan_start as ps

PLAN = {
    "type": "branch", "done_when": ["끝"],
    "branches": [{"goal": "a", "source": "Read", "depends_on": [], "delegate": "lookup", "returns": "x"}],
}
TURN = "C1:1.5"
FLOW_ENV = {"PLAN_GATE": "3", "AGENT_DELEGATION": "lookup,analyst", "TURN_ID": TURN}


def _stdout(plan: Any = PLAN, **event: Any) -> str:
    return json.dumps({"type": "result", "is_error": False, "structured_output": plan, **event})


def _script(tmp_path: Path, body: str) -> str:
    path = tmp_path / "fake-claude"
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


class FakeRunner:
    def __init__(self, result: OneShotResult | None = None, *, hold: bool = False) -> None:
        self.result = result or OneShotResult(stdout=_stdout(), returncode=0, elapsed_sec=3.04)
        self.killed = threading.Event()
        self._release = threading.Event()
        if not hold:
            self._release.set()

    def run(self) -> OneShotResult:
        self._release.wait(5)
        return self.result

    def kill(self) -> None:
        self.killed.set()
        self._release.set()


def _wait_for(predicate: Any, timeout: float = 3.0) -> None:
    end = time.time() + timeout
    while time.time() < end and not predicate():
        time.sleep(0.01)
    assert predicate()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class TestOneShotClaude:
    def test_command_has_no_tools_no_settings_and_the_schema(self) -> None:
        run = OneShotClaude(
            "p", model="haiku", env={}, timeout_sec=5, json_schema={"type": "object"}, executable="/x/claude",
        )
        cmd = run.command
        assert cmd[:3] == ["/x/claude", "-p", "--model"] and cmd[3] == "haiku"
        assert cmd[cmd.index("--tools") + 1] == "" and cmd[cmd.index("--setting-sources") + 1] == ""
        assert json.loads(cmd[cmd.index("--json-schema") + 1]) == {"type": "object"}
        assert "--json-schema" not in OneShotClaude("p", model="m", env={}, timeout_sec=5).command

    def test_runs_the_process_with_the_given_env_and_prompt_on_stdin(self, tmp_path: Path) -> None:
        exe = _script(tmp_path, 'cat > "$OUT_DIR/stdin"; echo "$MARKER" > "$OUT_DIR/marker"; echo \'{"a":1}\'\n')
        env = {"PATH": os.environ["PATH"], "OUT_DIR": str(tmp_path), "MARKER": "yes"}
        result = OneShotClaude("hello", model="haiku", env=env, timeout_sec=10, executable=exe).run()
        assert result.returncode == 0 and json.loads(result.stdout) == {"a": 1}
        assert (tmp_path / "stdin").read_text() == "hello" and (tmp_path / "marker").read_text() == "yes\n"

    def test_one_shot_env_is_added(self, tmp_path: Path) -> None:
        exe = _script(tmp_path, 'echo "$DISABLE_PROMPT_CACHING"\n')
        result = OneShotClaude("p", model="m", env={"PATH": os.environ["PATH"]}, timeout_sec=10, executable=exe).run()
        assert result.stdout.strip() == "1"

    def test_a_read_failure_still_reaps_the_child(self, tmp_path: Path) -> None:
        children: list[subprocess.Popen[str]] = []

        def failing_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[str]:
            child = subprocess.Popen(["sleep", "30"], **kwargs)
            children.append(child)

            def broken(*_a: Any, **_k: Any) -> tuple[str, str]:
                raise BrokenPipeError

            child.communicate = broken  # type: ignore[method-assign]
            return child

        result = OneShotClaude(
            "p", model="m", env={"PATH": os.environ["PATH"]}, timeout_sec=10, popen=failing_popen,
        ).run()

        assert result.error == "BrokenPipeError"
        assert children[0].returncode is not None
        for pipe in (children[0].stdin, children[0].stdout, children[0].stderr):
            if pipe is not None:
                pipe.close()

    @pytest.mark.slow
    def test_timeout_kills_the_process_group(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        exe = _script(tmp_path, 'sleep 30 & echo $! > "$OUT_DIR/child"; wait\n')
        env = {"PATH": os.environ["PATH"], "OUT_DIR": str(tmp_path)}
        real_communicate = subprocess.Popen.communicate

        def communicate_after_child_is_recorded(self: Any, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("timeout") is not None:
                _wait_for(lambda: (tmp_path / "child").exists() and (tmp_path / "child").stat().st_size > 0, 15)
                kwargs["timeout"] = 0.05
            return real_communicate(self, *args, **kwargs)

        monkeypatch.setattr(subprocess.Popen, "communicate", communicate_after_child_is_recorded)
        result = OneShotClaude("p", model="m", env=env, timeout_sec=30, executable=exe).run()
        assert result.timed_out and result.returncode is None
        child = int((tmp_path / "child").read_text())
        _wait_for(lambda: not _alive(child))

    @pytest.mark.slow
    def test_kill_from_another_thread_ends_a_running_call(self, tmp_path: Path) -> None:
        # exec keeps the script one process: a shell that forks `sleep` while the
        # kill lands can leave the child outside the killed group holding the
        # stdout pipe, so the call never returns.
        exe = _script(tmp_path, 'touch "$OUT_DIR/ready"; exec sleep 30\n')
        env = {"PATH": os.environ["PATH"], "OUT_DIR": str(tmp_path)}
        run = OneShotClaude("p", model="m", env=env, timeout_sec=30, executable=exe)
        box: list[OneShotResult] = []
        thread = threading.Thread(target=lambda: box.append(run.run()))
        thread.start()
        _wait_for(lambda: (tmp_path / "ready").exists(), 10)
        run.kill()
        thread.join(5)
        assert box and box[0].cancelled and not box[0].timed_out

    @pytest.mark.slow
    def test_kill_reaches_a_child_the_first_group_signal_missed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        real_killpg = os.killpg
        calls: list[int] = []

        def first_signal_reaches_only_the_leader(pgid: int, sig: int) -> None:
            calls.append(pgid)
            if len(calls) == 1:
                os.kill(pgid, sig)
                return
            real_killpg(pgid, sig)

        exe = _script(tmp_path, 'sleep 3000.17 & echo $! > "$OUT_DIR/child"; touch "$OUT_DIR/ready"; wait\n')
        env = {"PATH": os.environ["PATH"], "OUT_DIR": str(tmp_path)}
        run = OneShotClaude("p", model="m", env=env, timeout_sec=8, executable=exe)
        box: list[OneShotResult] = []
        thread = threading.Thread(target=lambda: box.append(run.run()))
        thread.start()
        try:
            _wait_for(lambda: (tmp_path / "ready").exists(), 10)
            monkeypatch.setattr(os, "killpg", first_signal_reaches_only_the_leader)
            run.kill()
            thread.join(4)
            assert box and box[0].cancelled and box[0].elapsed_sec < 4
        finally:
            if (tmp_path / "child").exists():
                with contextlib.suppress(OSError):
                    os.kill(int((tmp_path / "child").read_text()), signal.SIGKILL)
            thread.join(10)

    def test_kill_before_run_never_starts_the_process(self, tmp_path: Path) -> None:
        run = OneShotClaude("p", model="m", env={}, timeout_sec=5, executable=str(tmp_path / "missing"))
        run.kill()
        assert run.run().cancelled

    def test_missing_binary_is_an_error_result(self, tmp_path: Path) -> None:
        result = OneShotClaude("p", model="m", env={}, timeout_sec=5, executable=str(tmp_path / "missing")).run()
        assert result.error == "FileNotFoundError"

    def test_executable_prefers_the_configured_binary(self) -> None:
        assert claude_executable("/opt/claude") == "/opt/claude"
        assert claude_executable(None, {"PATH": "/nonexistent"}).endswith("/.local/bin/claude")


class TestParseOutcome:
    @pytest.mark.parametrize(("result", "status"), [
        (OneShotResult(timed_out=True), "timeout"),
        (OneShotResult(error="OSError"), "error:OSError"),
        (OneShotResult(stdout=_stdout(is_error=True), returncode=0), "error:cli"),
        (OneShotResult(stdout=_stdout(), returncode=1), "error:cli"),
        (OneShotResult(stdout="not json", returncode=0), "bad_output"),
        (OneShotResult(stdout=_stdout({"type": "nope"}), returncode=0), "bad_output"),
        (OneShotResult(stdout=_stdout(), returncode=0), "ok"),
    ])
    def test_status(self, result: OneShotResult, status: str) -> None:
        got, plan = parse_outcome(result)
        assert got == status and (plan is not None) is (status == "ok")


class TestPlanPrestart:
    def _make(self, tmp_path: Path, runner: FakeRunner) -> PlanPrestart:
        return PlanPrestart(runner, turn_id=TURN, model="haiku", directory=tmp_path)

    def test_the_result_file_holds_the_raw_plan_and_the_turn_id(self, tmp_path: Path) -> None:
        with self._make(tmp_path, FakeRunner()) as prestart:
            _wait_for(lambda: json.loads(prestart.path.read_text())["status"] == "ok")
            record = json.loads(prestart.path.read_text())
        assert record["turn_id"] == TURN and record["plan"] == PLAN and record["elapsed_sec"] == 3.0
        assert record["model"] == "haiku" and record["finished_at"] >= record["started_at"]

    def test_the_file_says_running_from_the_start(self, tmp_path: Path) -> None:
        with self._make(tmp_path, FakeRunner(hold=True)) as prestart:
            assert json.loads(prestart.path.read_text())["status"] == hook.RUNNING
            assert (hook.read({hook.ENV: str(prestart.path), "TURN_ID": TURN}) or {})["status"] == hook.RUNNING

    def test_a_call_longer_than_the_old_limit_is_delivered_without_a_kill(self, tmp_path: Path) -> None:
        slow = OneShotResult(stdout=_stdout(), returncode=0, elapsed_sec=25.0)
        runner = FakeRunner(slow)
        with self._make(tmp_path, runner) as prestart:
            _wait_for(lambda: json.loads(prestart.path.read_text())["status"] == "ok")
            record = json.loads(prestart.path.read_text())
            assert not runner.killed.is_set()
        assert record["elapsed_sec"] == 25.0 and record["timeout_sec"] == TIMEOUT_SEC > 25.0

    def test_leaving_kills_a_running_call_and_removes_the_files(self, tmp_path: Path) -> None:
        runner = FakeRunner(hold=True)
        with self._make(tmp_path, runner) as prestart:
            hook._claim_path(prestart.path).write_text("gate")
        assert runner.killed.is_set()
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize(("result", "status"), [
        (OneShotResult(timed_out=True, elapsed_sec=20.0), "timeout"),
        (OneShotResult(stdout=_stdout(is_error=True), returncode=1), "error:cli"),
        (OneShotResult(stdout="{", returncode=0), "bad_output"),
    ])
    def test_a_failure_is_written_as_its_status(self, tmp_path: Path, result: OneShotResult, status: str) -> None:
        with self._make(tmp_path, FakeRunner(result)) as prestart:
            _wait_for(lambda: json.loads(prestart.path.read_text())["status"] != hook.RUNNING)
            record = json.loads(prestart.path.read_text())
        assert record["status"] == status and record["plan"] is None

    def test_a_runner_that_raises_is_a_recorded_failure(self, tmp_path: Path) -> None:
        class Boom(FakeRunner):
            def run(self) -> OneShotResult:
                raise RuntimeError("x")

        with self._make(tmp_path, Boom()) as prestart:
            _wait_for(lambda: json.loads(prestart.path.read_text())["status"] == "error:RuntimeError")

    def test_a_late_result_after_leaving_writes_nothing(self, tmp_path: Path) -> None:
        with self._make(tmp_path, FakeRunner(hold=True)) as prestart:
            pass
        time.sleep(0.1)
        assert not prestart.path.exists()


class TestPlannerCall:
    def test_prompt_and_schema_follow_the_turn_env(self) -> None:
        env = {**FLOW_ENV, ps.INTAKE_ENV: "1", ps.INTAKE_SCHEMA_ENV: "2"}
        prompt, schema = planner_call(env, "요청 본문", "[10:00 사용자] 앞 대화")
        assert prompt.endswith(f"요청 본문\n\n{pa.CONTEXT_HEAD}\n[10:00 사용자] 앞 대화\n")
        assert "inputs" in schema["properties"]
        delegates = schema["properties"]["branches"]["items"]["properties"]["delegate"]["enum"]
        assert delegates == ["none", "lookup", "analyst"]

    def test_without_context_readers_the_request_stands_alone(self) -> None:
        prompt, _ = planner_call(FLOW_ENV, "요청 본문", "앞 대화")
        assert prompt.endswith("요청 본문") and "앞 대화" not in prompt


class _Engine:
    def __init__(self, name: str = "claude", *, spec_missing: bool = False) -> None:
        self._name = name
        self._spec_missing = spec_missing

    @property
    def spec(self) -> Any:
        if self._spec_missing:
            raise ConfigError("engine block missing")
        return SimpleNamespace(binary=Path("/opt/bin/claude"))

    def serving_name(self) -> str:
        return self._name

    def environment_policy(self) -> ClaudeEnvironmentPolicy:
        return ClaudeEnvironmentPolicy("bot", None)


class _Host(PlanStageMixin):
    def __init__(self, *, on: bool = True, engine: str = "claude", spec_missing: bool = False) -> None:
        self._engine = _Engine(engine, spec_missing=spec_missing)  # type: ignore[assignment]
        self._plan_prestart = on
        self._transcript_file = None
        self._plan_workflows: Any = {}
        self._plan_intake = False
        self._plan_result: Any = None
        self.launched: list[dict[str, Any]] = []
        self.runner = FakeRunner(hold=True)

    def _oneshot_claude(self, prompt: str, **kwargs: Any) -> Any:  # type: ignore[override]
        self.launched.append({"prompt": prompt, **kwargs})
        return self.runner


HEADER = "[이 요청의 값. 사람이 쓴 말이 아니라 봇이 붙인 것이다]\n[10:00 사용자] 요청"


def _turn(tmp_path: Path, env: dict[str, str], **extra: Any) -> Any:
    request = _request(tmp_path, ToolSelection.allow(["Agent", "Read"]))
    request = type(request)(**{**request.__dict__, "prompt": HEADER, "engine_env": env, **extra})
    return SimpleNamespace(request=request, workdir=tmp_path)


class TestStage:
    def test_off_launches_nothing_and_leaves_the_env_alone(self, tmp_path: Path) -> None:
        host = _Host(on=False)
        turn = _turn(tmp_path, dict(FLOW_ENV))
        with host._plan_prestart_stage(turn):
            pass
        assert host.launched == [] and pa.PRESTART_ENV not in turn.request.engine_env

    @pytest.mark.parametrize(("env", "engine"), [
        ({"TURN_ID": TURN}, "claude"),
        ({k: v for k, v in FLOW_ENV.items() if k != "PLAN_GATE"}, "claude"),
        ({k: v for k, v in FLOW_ENV.items() if k != "AGENT_DELEGATION"}, "claude"),
        (dict(FLOW_ENV), "codex"),
    ])
    def test_not_started_without_a_delegating_plan_flow_turn_on_claude(
        self, tmp_path: Path, env: dict[str, str], engine: str,
    ) -> None:
        host = _Host(engine=engine)
        turn = _turn(tmp_path, env)
        with host._plan_prestart_stage(turn):
            pass
        assert host.launched == [] and pa.PRESTART_ENV not in turn.request.engine_env

    def test_on_launches_once_and_hands_the_path_to_the_engine_env(self, tmp_path: Path) -> None:
        host = _Host()
        turn = _turn(tmp_path, dict(FLOW_ENV))
        with host._plan_prestart_stage(turn):
            path = Path(turn.request.engine_env[pa.PRESTART_ENV])
            assert json.loads(path.read_text())["turn_id"] == TURN
        assert len(host.launched) == 1 and host.runner.killed.is_set() and not path.exists()
        call = host.launched[0]
        assert call["prompt"].endswith("[10:00 사용자] 요청") and "이 요청의 값" not in call["prompt"]
        assert call["model"] == "haiku" and call["executable"] == "/opt/bin/claude"
        assert call["env"]["BOT_PROFILE"] == "bot" and "PLAN_GATE" in call["env"]

    def test_an_engine_without_a_profile_block_still_starts_the_planner(self, tmp_path: Path) -> None:
        host = _Host(spec_missing=True)
        turn = _turn(tmp_path, dict(FLOW_ENV))
        with host._plan_prestart_stage(turn):
            pass
        assert len(host.launched) == 1

    @pytest.mark.parametrize("interactive", [False, True])
    def test_the_start_does_not_depend_on_the_transport(self, tmp_path: Path, interactive: bool) -> None:
        host = _Host()
        turn = _turn(tmp_path, dict(FLOW_ENV), interactive_session=interactive)
        with host._plan_prestart_stage(turn):
            pass
        assert len(host.launched) == 1


class TestWiring:
    def test_setting_defaults_off(self) -> None:
        from slack_cli_agent.config.settings import RuntimeSettings

        assert RuntimeSettings().plan_prestart is False
        assert RuntimeSettings().override({"plan_prestart": True}).plan_prestart is True

    def test_the_env_name_passes_the_engine_allow_list(self) -> None:
        assert pa.PRESTART_ENV in ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS
        env = ClaudeEnvironmentPolicy("bot", None).build({pa.PRESTART_ENV: "/tmp/x.json", "TURN_ID": TURN})
        assert env[pa.PRESTART_ENV] == "/tmp/x.json"


class TestAuditFields:
    def _fields(self, plan: dict[str, Any], start: float = 100.0) -> dict[str, Any]:
        host = _Host()
        host._plan_workflows = {}
        host._plan_intake = True
        host._plan_result = lambda engine, session, workdir: plan
        return host._plan_workflow_fields("sid", workdir=None, start=start)

    def test_serial_plan_gets_the_ready_time_only(self) -> None:
        fields = self._fields({"status": "ok", "finished_at": 112.0})
        assert fields == {"plan_status": "ok", "plan_ready_sec": 12.0}

    def test_gate_delivery_fields(self) -> None:
        fields = self._fields({
            "status": "ok", "finished_at": 114.0, "delivery": "gate", "wait_sec": 2.1,
            "prestart_status": "ok", "prestart_elapsed_sec": 11.5,
        })
        assert fields == {
            "plan_status": "ok", "plan_ready_sec": 14.0, "plan_delivery": "gate", "plan_wait_sec": 2.1,
            "plan_prestart_status": "ok", "plan_prestart_sec": 11.5,
        }

    def test_a_failed_prestart_reads_as_serial(self) -> None:
        fields = self._fields({"status": "ok", "finished_at": 130.0, "prestart_status": "timeout"})
        assert fields["plan_delivery"] == "serial" and fields["plan_prestart_status"] == "timeout"
