"""One tool-less `claude -p` call: its command, environment, time limit and process cleanup."""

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
from typing import Any

import pytest

from slack_cli_agent.core.oneshot_claude import OneShotClaude, OneShotResult, claude_executable


def _script(tmp_path: Path, body: str) -> str:
    path = tmp_path / "fake-claude"
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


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

            child.communicate = broken  # type: ignore[method-assign]  # - stands in for a failed read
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


HEADER = "[이 요청의 값. 사람이 쓴 말이 아니라 봇이 붙인 것이다]\n[10:00 사용자] 요청"
