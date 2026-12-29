"""InteractiveTransport on a fake pty, a fake clock and hook files written by the test."""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.config.paths import claude_project_slug
from slack_cli_agent.engine.claude_interactive import exit_handoff
from slack_cli_agent.engine.claude_interactive import transport as transport_mod
from slack_cli_agent.engine.claude_interactive.argv import (
    InteractiveArgvError,
    to_interactive_argv,
)
from slack_cli_agent.engine.claude_interactive.env import interactive_env
from slack_cli_agent.engine.claude_interactive.exit_handoff import CostBackfill, PendingExits
from slack_cli_agent.engine.claude_interactive.pty_driver import (
    LIVE_BACKENDS,
    FakeClock,
    FakePtyBackend,
    ScriptedChunk,
)
from slack_cli_agent.engine.claude_interactive.transport import (
    InteractiveTransport,
    transcript_path_for,
)
from slack_cli_agent.engine.claude_interactive.tui_dialogs import strip_screen
from slack_cli_agent.engine.stream import StreamedProcess

SID = "11111111-1111-1111-1111-111111111111"
SHIM = "/py/python"
ADD_DIR_SCREEN = "Adding a new directory\r\n 1. No\r\n 2. Yes, add it\r\n"
UNKNOWN_SCREEN = "Something new\r\n Enter to confirm \xb7 Esc to cancel"
PERMISSION_SCREEN = "Do you want to create x.txt?\r\n 1. Yes 3. No \r\n esc to cancel"
BOT_STOP_HOOK = {"hooks": [{"type": "command", "command": "bot-stop"}]}


def ScreenTail(raw: str) -> str:
    return strip_screen(raw)


def make_cmd(finish_hook_timeout: float | None = None) -> list[str]:
    stop_entry = json.loads(json.dumps(BOT_STOP_HOOK))
    if finish_hook_timeout is not None:
        stop_entry["hooks"].append(
            {"type": "command", "command": "python /x/guard/finish_hook.py", "timeout": finish_hook_timeout},
        )
    settings = {"hooks": {"Stop": [stop_entry]}, "permissions": {}}
    return [
        "claude", "-p", "--output-format", "json", "--model", "m", "--settings", json.dumps(settings),
        "--session-id", SID, "--", "안녕 -p",
    ]


class ScriptedBackend(FakePtyBackend):
    """Runs a callback on each read with the clock time, so hook files appear on schedule."""

    def __init__(self, clock: FakeClock, on_read: Callable[[float, FakePtyBackend], None], script: Any = ()) -> None:
        super().__init__(list(script), clock=clock)
        self._on_read = on_read

    def read(self, timeout: float) -> bytes:
        self._on_read(self._clock.now(), self)  # type: ignore[union-attr]
        return super().read(timeout)


def hook(turn_dir: Path, name: str, at: float, **payload: Any) -> None:
    stamp = int(at * 1e9)
    (turn_dir / f"{name}-{stamp}.json").write_text(
        json.dumps({"hook_event_name": name, "prompt_id": "p1", "session_id": SID, **payload}), encoding="utf-8",
    )


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.clock = FakeClock()
        self.turn_dirs: list[Path] = []
        self.argvs: list[list[str]] = []
        self.backends: list[ScriptedBackend] = []
        self.fallback_calls: list[list[str]] = []
        self.fallback_timeouts: list[float] = []
        self.on_read: Callable[[Path, float, FakePtyBackend], None] = lambda *_: None
        self.script: list[str] = []
        self.finish_hook_timeout: float | None = None
        self.pending_exits = PendingExits()
        self.exit_jobs: list[Callable[[], None]] = []
        #: When True the background exit runs right where it is scheduled; otherwise the test runs it.
        self.inline_exit = True
        self.refuse_threads = False
        self.backfills: list[dict[str, Any]] = []

    def run_exit(self, job: Callable[[], None]) -> None:
        if self.refuse_threads:
            raise RuntimeError("can't start new thread")
        if self.inline_exit:
            job()
        else:
            self.exit_jobs.append(job)

    def factory(self, argv: list[str], env: Any, cwd: str) -> ScriptedBackend:
        self.argvs.append(argv)
        settings = json.loads(argv[argv.index("--settings") + 1])
        turn_dir = Path(settings["hooks"]["Stop"][1]["hooks"][0]["command"].split()[-1])
        self.turn_dirs.append(turn_dir)
        backend = ScriptedBackend(self.clock, lambda t, b: self.on_read(turn_dir, t, b), self.script)
        self.backends.append(backend)
        return backend

    def fallback(self, cmd: list[str], cwd: str, timeout: float, env: Any, on_line: Any) -> StreamedProcess:
        self.fallback_calls.append(cmd)
        self.fallback_timeouts.append(timeout)
        return StreamedProcess(cmd, 0, '{"type":"result","result":"from -p"}', "warn\n", output_truncated=False)

    def transport(self) -> InteractiveTransport:
        return InteractiveTransport(
            SHIM, clock=self.clock, backend_factory=self.factory, fallback_runner=self.fallback,
            startup_timeout=30.0, pending_exits=self.pending_exits, exit_runner=self.run_exit,
            cost_backfill=CostBackfill(sink=lambda **fields: self.backfills.append(fields)),
        )

    def run(self, timeout: float = 100.0) -> StreamedProcess:
        env = {"HOME": str(self.tmp), "CLAUDE_CODE_TMPDIR": str(self.tmp), "CI": "1"}
        return self.transport().run(
            make_cmd(self.finish_hook_timeout), str(self.tmp / "cwd"), timeout, env,
        )


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    (tmp_path / "cwd").mkdir()
    return Harness(tmp_path)


def test_slug_and_transcript_path(tmp_path: Path) -> None:
    assert claude_project_slug("/Users/Shared/shinji-work") == "-Users-Shared-shinji-work"
    assert claude_project_slug("/a/ba_bot.x") == "-a-ba-bot-x"
    path = transcript_path_for({"HOME": "/h"}, "/Users/Shared/w", SID)
    assert path == Path(f"/h/.claude/projects/-Users-Shared-w/{SID}.jsonl")


def test_argv_merges_hooks_and_drops_flags() -> None:
    argv = to_interactive_argv(make_cmd(), Path("/t d"), SHIM)
    assert "-p" not in argv[:argv.index("--")] and "--output-format" not in argv and "json" not in argv
    assert argv[-2:] == ["--", "안녕 -p"]
    hooks = json.loads(argv[argv.index("--settings") + 1])["hooks"]
    assert hooks["Stop"][0] == BOT_STOP_HOOK
    assert len(hooks["Stop"]) == 2
    assert set(hooks) == {
        "Stop", "SubagentStop", "TeammateIdle", "UserPromptSubmit", "StopFailure", "SessionEnd", "PreToolUse",
    }
    assert hooks["PreToolUse"] == [{"matcher": "Agent", **hooks["Stop"][1]}]
    assert hooks["Stop"][1]["hooks"][0]["command"].endswith("stop_shim '/t d'")


@pytest.mark.parametrize("drop", ["-p", "--output-format", "--settings"])
def test_argv_missing_flag_raises(drop: str) -> None:
    cmd = make_cmd()
    index = cmd.index(drop)
    del cmd[index:index + (1 if drop == "-p" else 2)]
    with pytest.raises(InteractiveArgvError):
        to_interactive_argv(cmd, Path("/t"), SHIM)


def test_env_drops_ci_and_sets_teams() -> None:
    env = interactive_env({"CI": "1", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1", "A": "b"})
    assert "CI" not in env and env["A"] == "b"
    assert env["CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"] == "1" and env["TERM"] == "xterm-256color"
    assert env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"


def write_transcript(home: Path, cwd: str, session_id: str, rows: list[dict[str, Any]]) -> None:
    path = transcript_path_for({"HOME": str(home)}, cwd, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_normal_turn(harness: Harness) -> None:
    harness.script = [ADD_DIR_SCREEN]

    def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
        if now >= 6 and not list(turn_dir.glob("UserPromptSubmit-*")):
            hook(turn_dir, "UserPromptSubmit", 6)
        if now >= 8 and not list(turn_dir.glob("Stop-*")):
            hook(turn_dir, "Stop", 8, last_assistant_message="답변", stop_hook_active=False)

    harness.on_read = on_read
    done = harness.run()
    assert done.returncode == 0 and done.stderr == ""
    result = json.loads(done.stdout)
    assert result["result"] == "답변" and result["session_id"] == SID and not result["is_error"]
    assert result["interactive"]["execution_path"] == "interactive"
    assert harness.backends[0].exit_sent and harness.backends[0].terminated
    assert not harness.turn_dirs[0].exists()
    assert harness.fallback_calls == []


def test_team_turn_waits_for_teammates(harness: Harness) -> None:
    def both_done(turn_dir: Path) -> None:
        hook(turn_dir, "TeammateIdle", 5, teammate_name="beta")
        hook(turn_dir, "Stop", 5, last_assistant_message="DONE ALPHA BETA")

    def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
        marks = {
            1: lambda: hook(turn_dir, "UserPromptSubmit", 1),
            3: lambda: hook(turn_dir, "Stop", 3, last_assistant_message="[[침묵]]", background_tasks=[
                {"id": "a", "type": "teammate"}, {"id": "b", "type": "teammate"}]),
            4: lambda: hook(turn_dir, "TeammateIdle", 4, teammate_name="alpha"),
            5: lambda: both_done(turn_dir),
        }
        for at, action in marks.items():
            if now >= at and not (turn_dir / f"mark{at}").exists():
                (turn_dir / f"mark{at}").write_text("")
                action()

    harness.on_read = on_read
    done = harness.run()
    result = json.loads(done.stdout)
    assert result["result"] == "DONE ALPHA BETA"
    assert result["interactive"]["teammate_count"] == 2
    assert result["interactive"]["completion_reason"] == "teammates_idle"


def test_unknown_dialog_falls_back_to_p(harness: Harness) -> None:
    harness.script = [UNKNOWN_SCREEN]
    done = harness.run()
    assert harness.fallback_calls == [make_cmd()]
    assert done.stderr.startswith("interactive_fallback=startup:unknown_dialog\n")
    fallback = json.loads(done.stdout)
    assert fallback["result"] == "from -p"
    assert fallback["interactive"] == {"execution_path": "interactive_fallback"}
    assert harness.backends[0].terminated and harness.backends[0].written == []


def test_startup_screen_log_masks_credentials(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    harness.script = ["CLAUDE_CODE_OAUTH_TOKEN=leakvalue123\r\n" + UNKNOWN_SCREEN]
    with caplog.at_level(logging.WARNING):
        harness.run()
    joined = " ".join(r.getMessage() for r in caplog.records)
    assert "대화형 기동 화면 끝" in joined
    assert "leakvalue123" not in joined


def test_bad_argv_falls_back(harness: Harness) -> None:
    cmd = make_cmd()
    cmd.remove("-p")
    done = harness.transport().run(cmd, str(harness.tmp), 10, {"HOME": str(harness.tmp)})
    assert done.stderr.startswith("interactive_fallback=argv:")
    assert harness.backends == []


def test_timeout_raises_and_terminates(harness: Harness) -> None:
    def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
        if now >= 1 and not list(turn_dir.glob("UserPromptSubmit-*")):
            hook(turn_dir, "UserPromptSubmit", 1)

    harness.on_read = on_read
    with pytest.raises(subprocess.TimeoutExpired):
        harness.run(timeout=30.0)
    assert harness.backends[0].terminated


def test_permission_prompt_after_delivery_is_denied(harness: Harness) -> None:
    def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
        if now >= 1 and not list(turn_dir.glob("UserPromptSubmit-*")):
            hook(turn_dir, "UserPromptSubmit", 1)
        if now >= 3 and not (turn_dir / "shown").exists():
            (turn_dir / "shown").write_text("")
            backend._script.append(ScriptedChunk(PERMISSION_SCREEN))
        if "\x1b" in backend.written and not list(turn_dir.glob("Stop-*")):
            hook(turn_dir, "Stop", now, last_assistant_message="거부됨", stop_hook_active=True)

    harness.on_read = on_read
    result = json.loads(harness.run().stdout)
    assert result["interactive"]["permission_prompts_denied"] == 1
    assert "Doyouwantto" in result["interactive"]["permission_prompt_first"]
    assert "\r" not in harness.backends[0].written[:1]


def test_startup_failure_fallback_gets_true_remaining_time(harness: Harness) -> None:
    harness.script = [UNKNOWN_SCREEN]
    harness.run(timeout=7.5)
    assert harness.fallback_timeouts == [7.5 - harness.clock.now()]
    assert 0 < harness.fallback_timeouts[0] <= 7.5


def test_startup_failure_past_deadline_raises_timeout(harness: Harness) -> None:
    with pytest.raises(subprocess.TimeoutExpired):
        harness.run(timeout=5.0)
    assert harness.fallback_calls == []
    assert harness.backends[0].terminated


def _deliver_and_stop(turn_dir: Path, now: float) -> None:
    if now >= 1 and not list(turn_dir.glob("UserPromptSubmit-*")):
        hook(turn_dir, "UserPromptSubmit", 1)
    if now >= 2 and not list(turn_dir.glob("Stop-*")):
        hook(turn_dir, "Stop", 2, last_assistant_message="끝")


def test_unresponsive_exit_does_not_hold_the_result(harness: Harness) -> None:
    class Stubborn(ScriptedBackend):
        def send_exit(self) -> None:
            self.exit_sent = True

    def factory(argv: list[str], env: Any, cwd: str) -> ScriptedBackend:
        base = harness.factory(argv, env, cwd)
        backend = Stubborn(harness.clock, base._on_read)
        harness.backends[-1] = backend
        return backend

    harness.inline_exit = False
    harness.on_read = lambda turn_dir, now, backend: _deliver_and_stop(turn_dir, now)
    transport = harness.transport()
    transport.backend_factory = factory
    env = {"HOME": str(harness.tmp), "CLAUDE_CODE_TMPDIR": str(harness.tmp)}
    done = transport.run(make_cmd(), str(harness.tmp / "cwd"), 4.0, env)
    assert json.loads(done.stdout)["result"] == "끝"
    returned_at = harness.clock.now()
    assert returned_at <= 4.0 + 0.5
    backend = harness.backends[0]
    assert backend.exit_sent and not backend.terminated
    (job,) = harness.exit_jobs
    job()
    assert backend.terminated
    assert harness.clock.now() - returned_at <= exit_handoff.EXIT_WAIT_S + 0.5
    assert backend.terminate_graces[0] == exit_handoff.TERMINATE_GRACE


def test_result_returns_before_exit_and_registration_lasts_until_it_is_gone(harness: Harness) -> None:
    harness.inline_exit = False
    harness.on_read = lambda turn_dir, now, backend: _deliver_and_stop(turn_dir, now)
    done = harness.run()
    assert json.loads(done.stdout)["result"] == "끝"
    backend = harness.backends[0]
    assert backend.exit_sent and not backend.terminated
    assert backend in LIVE_BACKENDS.snapshot()
    assert harness.pending_exits.is_pending(SID)
    assert harness.turn_dirs[0].exists()
    tail = json.loads(done.stdout)["interactive"]["tail_sec"]
    assert tail["exit_wait_sec"] == 0 and tail["terminate_sec"] == 0
    harness.exit_jobs[0]()
    assert backend.terminated
    assert backend not in LIVE_BACKENDS.snapshot()
    assert not harness.pending_exits.is_pending(SID)
    assert not harness.turn_dirs[0].exists()


def test_worker_shutdown_reaps_a_pending_exit(harness: Harness) -> None:
    harness.inline_exit = False
    harness.on_read = lambda turn_dir, now, backend: _deliver_and_stop(turn_dir, now)
    harness.run()
    backend = harness.backends[0]
    LIVE_BACKENDS.terminate_all()
    assert backend.terminated
    harness.exit_jobs[0]()
    assert not harness.pending_exits.is_pending(SID)


def test_failed_job_still_releases_the_session(harness: Harness) -> None:
    class Broken(ScriptedBackend):
        def poll(self) -> int | None:
            return None

        def read(self, timeout: float) -> bytes:
            if self.exit_sent:
                raise OSError("pty gone")
            return super().read(timeout)

    def factory(argv: list[str], env: Any, cwd: str) -> ScriptedBackend:
        base = harness.factory(argv, env, cwd)
        backend = Broken(harness.clock, base._on_read)
        harness.backends[-1] = backend
        return backend

    harness.inline_exit = False
    harness.on_read = lambda turn_dir, now, backend: _deliver_and_stop(turn_dir, now)
    transport = harness.transport()
    transport.backend_factory = factory
    env = {"HOME": str(harness.tmp), "CLAUDE_CODE_TMPDIR": str(harness.tmp)}
    transport.run(make_cmd(), str(harness.tmp / "cwd"), 100.0, env)
    with pytest.raises(OSError):
        harness.exit_jobs[0]()
    assert harness.backends[0].terminated
    assert not harness.pending_exits.is_pending(SID)
    assert harness.backends[0] not in LIVE_BACKENDS.snapshot()


def test_permission_lookalike_text_gets_no_escape(harness: Harness) -> None:
    quote = "Do you want to know? The docs say press esc to cancel a prompt.\r\n"

    def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
        _deliver_and_stop(turn_dir, now)
        if now >= 1 and not (turn_dir / "shown").exists():
            (turn_dir / "shown").write_text("")
            backend._script.append(ScriptedChunk(quote))

    harness.on_read = on_read
    result = json.loads(harness.run().stdout)
    assert "permission_prompts_denied" not in result["interactive"]
    assert "\x1b" not in harness.backends[0].written


def test_measured_permission_prompt_text_is_denied(harness: Harness) -> None:
    measured = (
        "Do you want to create m5-probe.txt?\r\n 1. Yes\r\n 2. Yes, and allow Claude to edit files in this "
        "project's .claude folder for this session\r\n 3. No\r\n tab to amend \xb7 ctrl+x r to report "
        "unwanted prompt \xb7 esc to cancel"
    )
    assert InteractiveTransport.is_permission_prompt(ScreenTail(measured))


def test_prompt_after_stop_is_not_answered(harness: Harness) -> None:
    def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
        _deliver_and_stop(turn_dir, now)
        if now >= 2 and not (turn_dir / "shown").exists():
            (turn_dir / "shown").write_text("")
            backend._script.append(ScriptedChunk(PERMISSION_SCREEN))

    harness.on_read = on_read
    harness.run()
    assert "\x1b" not in harness.backends[0].written


def test_stop_failure_shaped_like_p_api_error(harness: Harness) -> None:
    write_transcript(harness.tmp, str(harness.tmp / "cwd"), SID, [])

    def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
        if now >= 1 and not list(turn_dir.glob("UserPromptSubmit-*")):
            hook(turn_dir, "UserPromptSubmit", 1)
        if now >= 2 and not list(turn_dir.glob("StopFailure-*")):
            hook(turn_dir, "StopFailure", 2, error="authentication_failed",
                 last_assistant_message="Please run /login · API Error: 401")
            write_transcript(harness.tmp, str(harness.tmp / "cwd"), SID, [
                {"type": "assistant", "isApiErrorMessage": True, "apiErrorStatus": 401,
                 "message": {"id": "x", "model": "<synthetic>", "usage": {}}},
                {"type": "cost-state", "totalCostUSD": 1.5, "modelUsage": {"m": {"inputTokens": 3, "costUSD": 1.5}}},
            ])

    harness.on_read = on_read
    done = harness.run()
    result = json.loads(done.stdout)
    assert done.returncode == 1 and result["is_error"] and result["subtype"] == "success"
    assert result["api_error_status"] == 401 and result["terminal_reason"] == "api_error"
    assert result["result"].startswith("Please run /login")
    assert result["total_cost_usd"] == 1.5 and result["modelUsage"]["m"]["costUSD"] == 1.5


def _team_hooks(turn_dir: Path, now: float) -> None:
    if now >= 1 and not list(turn_dir.glob("UserPromptSubmit-*")):
        hook(turn_dir, "UserPromptSubmit", 1)
    if now >= 2 and not list(turn_dir.glob("PreToolUse-*")):
        hook(turn_dir, "PreToolUse", 2, tool_name="Agent", tool_input={"name": "t1", "team_name": "tm"})


def test_timeout_carries_incomplete_block_and_teammates(harness: Harness) -> None:
    harness.on_read = lambda turn_dir, now, backend: _team_hooks(turn_dir, now)
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        harness.run(timeout=30.0)
    block = json.loads(raised.value.output)["interactive"]
    assert block["execution_path"] == "interactive"
    assert block["completion_reason"] == "timeout" and block["incomplete"] is True
    assert block["teammate_count"] == 1
    assert str(raised.value.stderr) == "interactive_timeout\n"
    assert harness.backends[0].terminated


def test_startup_timeout_carries_incomplete_block(harness: Harness) -> None:
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        harness.run(timeout=5.0)
    block = json.loads(raised.value.output)["interactive"]
    assert block["completion_reason"] == "timeout" and block["incomplete"] is True
    assert harness.backends[0].terminated


def test_process_exit_without_result_is_recorded(harness: Harness) -> None:
    def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
        _team_hooks(turn_dir, now)
        if now >= 3:
            backend._returncode = 7

    harness.on_read = on_read
    done = harness.run()
    assert done.returncode != 0 and done.stderr == "interactive_exited_without_result\n"
    block = json.loads(done.stdout)["interactive"]
    assert block["completion_reason"] == "process_exit" and block["incomplete"] is True
    assert block["teammate_count"] == 1


def test_stop_failure_is_marked_incomplete(harness: Harness) -> None:
    write_transcript(harness.tmp, str(harness.tmp / "cwd"), SID, [])

    def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
        if now >= 1 and not list(turn_dir.glob("UserPromptSubmit-*")):
            hook(turn_dir, "UserPromptSubmit", 1)
        if now >= 2 and not list(turn_dir.glob("StopFailure-*")):
            hook(turn_dir, "StopFailure", 2, error="rate_limit", last_assistant_message="limit")

    harness.on_read = on_read
    block = json.loads(harness.run().stdout)["interactive"]
    assert block["completion_reason"] == "stop_failure" and block["incomplete"] is True


def test_normal_stop_has_no_incomplete_key(harness: Harness) -> None:
    harness.on_read = lambda turn_dir, now, backend: _deliver_and_stop(turn_dir, now)
    block = json.loads(harness.run().stdout)["interactive"]
    assert block["completion_reason"] == "stop" and "incomplete" not in block


def test_exception_while_driving_still_kills_group(harness: Harness) -> None:
    def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
        _deliver_and_stop(turn_dir, now)
        if now >= 3:
            raise RuntimeError("boom")

    harness.on_read = on_read
    harness.script = []
    with pytest.raises(RuntimeError):
        harness.run(timeout=1000.0)
    assert harness.backends[0].terminated


def test_exception_during_startup_still_kills_group(harness: Harness) -> None:
    def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
        raise RuntimeError("boom")

    harness.on_read = on_read
    with pytest.raises(RuntimeError):
        harness.run()
    assert harness.backends[0].terminated


def test_exception_while_rendering_still_kills_group(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    harness.on_read = lambda turn_dir, now, backend: _deliver_and_stop(turn_dir, now)

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("render")

    monkeypatch.setattr("slack_cli_agent.engine.claude_interactive.transport.compute_delta", broken)
    with pytest.raises(RuntimeError):
        harness.run()
    assert harness.backends[0].terminated


def test_backend_is_registered_while_live_and_dropped_after(harness: Harness) -> None:
    seen: list[bool] = []

    def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
        seen.append(backend in LIVE_BACKENDS.snapshot())
        _deliver_and_stop(turn_dir, now)

    harness.on_read = on_read
    harness.run()
    assert seen and all(seen)
    assert harness.backends[0] not in LIVE_BACKENDS.snapshot()


def test_registry_is_cleared_when_the_turn_raises(harness: Harness) -> None:
    harness.on_read = lambda turn_dir, now, backend: _team_hooks(turn_dir, now)
    with pytest.raises(subprocess.TimeoutExpired):
        harness.run(timeout=30.0)
    assert harness.backends[0] not in LIVE_BACKENDS.snapshot()


class TestTransportWiring:
    def _engine(self, tmp_path: Path, **options: Any) -> Any:
        from test_engine import SETTINGS, claude_profile

        from slack_cli_agent.engine.claude import ClaudeEngine

        return ClaudeEngine(claude_profile(tmp_path, options=options), SETTINGS)

    def test_option_absent_has_no_transport(self, tmp_path: Path) -> None:
        from test_engine import request

        engine = self._engine(tmp_path)
        assert engine.transport_for(request()) is None
        assert engine.transport_for(request(interactive_session=True)) is None

    def test_interactive_option_and_dm_flag_give_transport(self, tmp_path: Path) -> None:
        from test_engine import request

        engine = self._engine(tmp_path, dm_session="interactive")
        assert engine.transport_for(request()) is None
        assert isinstance(engine.transport_for(request(interactive_session=True)), InteractiveTransport)


def _write_cost_row(harness: Harness) -> None:
    path = transcript_path_for({"HOME": str(harness.tmp)}, str(harness.tmp / "cwd"), SID)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"type": "cost-state", "totalCostUSD": 0.5, "modelUsage": {"m": {"inputTokens": 1, "costUSD": 0.5}}}
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")


def test_result_waits_for_the_cost_row_only_up_to_the_bound(harness: Harness) -> None:
    harness.inline_exit = False
    harness.on_read = lambda turn_dir, now, backend: _deliver_and_stop(turn_dir, now)
    done = harness.run()
    assert "total_cost_usd" not in json.loads(done.stdout)
    # No cost row ever came: the wait used its bound, not the whole exit.
    assert harness.clock.now() < 4.0 + transport_mod.COST_ROW_WAIT_S + 0.5


def test_result_carries_cost_when_the_row_lands_after_exit_is_sent(harness: Harness) -> None:
    class WritesCostOnExit(ScriptedBackend):
        def send_exit(self) -> None:
            super().send_exit()
            _write_cost_row(harness)

    def factory(argv: list[str], env: Any, cwd: str) -> ScriptedBackend:
        base = harness.factory(argv, env, cwd)
        backend = WritesCostOnExit(harness.clock, base._on_read)
        harness.backends[-1] = backend
        return backend

    harness.inline_exit = False
    harness.on_read = lambda turn_dir, now, backend: _deliver_and_stop(turn_dir, now)
    transport = harness.transport()
    transport.backend_factory = factory
    env = {"HOME": str(harness.tmp), "CLAUDE_CODE_TMPDIR": str(harness.tmp)}
    done = transport.run(make_cmd(), str(harness.tmp / "cwd"), 100.0, env)
    assert json.loads(done.stdout)["total_cost_usd"] == 0.5


def test_cost_row_after_render_is_backfilled_when_the_exit_ends(harness: Harness) -> None:
    harness.inline_exit = False
    harness.on_read = lambda turn_dir, now, backend: _deliver_and_stop(turn_dir, now)
    done = harness.run()
    block = json.loads(done.stdout)["interactive"]
    assert block["cost_row"] == "pending"
    assert "total_cost_usd" not in json.loads(done.stdout)
    # The reply did not wait past the bound.
    assert harness.clock.now() < 4.0 + transport_mod.COST_ROW_WAIT_S + 0.5
    assert harness.backfills == []

    _write_cost_row(harness)
    harness.exit_jobs[0]()
    (record,) = harness.backfills
    assert record["found"] is True
    assert record["session_id"] == SID
    assert record["prompt_id"] == "p1"
    assert record["model_usage"]["m"]["cost_usd"] == 0.5
    assert record["model_usage_session"] == SID
    assert record["latency_sec"] >= transport_mod.COST_ROW_WAIT_S


def test_cost_row_that_never_lands_is_recorded_as_not_found(harness: Harness) -> None:
    harness.inline_exit = False
    harness.on_read = lambda turn_dir, now, backend: _deliver_and_stop(turn_dir, now)
    harness.run()
    harness.exit_jobs[0]()
    (record,) = harness.backfills
    assert record["found"] is False
    assert "model_usage" not in record


def test_cost_row_found_at_render_needs_no_backfill(harness: Harness) -> None:
    class WritesCostOnExit(ScriptedBackend):
        def send_exit(self) -> None:
            super().send_exit()
            _write_cost_row(harness)

    def factory(argv: list[str], env: Any, cwd: str) -> ScriptedBackend:
        base = harness.factory(argv, env, cwd)
        backend = WritesCostOnExit(harness.clock, base._on_read)
        harness.backends[-1] = backend
        return backend

    harness.on_read = lambda turn_dir, now, backend: _deliver_and_stop(turn_dir, now)
    transport = harness.transport()
    transport.backend_factory = factory
    env = {"HOME": str(harness.tmp), "CLAUDE_CODE_TMPDIR": str(harness.tmp)}
    done = transport.run(make_cmd(), str(harness.tmp / "cwd"), 100.0, env)
    assert json.loads(done.stdout)["interactive"]["cost_row"] == "render"
    assert harness.backfills == []


def test_thread_start_failure_exits_synchronously(harness: Harness) -> None:
    harness.refuse_threads = True
    harness.on_read = lambda turn_dir, now, backend: _deliver_and_stop(turn_dir, now)
    done = harness.run()
    assert json.loads(done.stdout)["result"] == "끝"
    assert harness.backends[0].terminated
    assert not harness.pending_exits.is_pending(SID)
    assert not harness.turn_dirs[0].exists()
