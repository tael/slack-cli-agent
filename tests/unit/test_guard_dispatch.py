"""guard/pretool/dispatch: every PreToolUse guard in one hook process."""

from __future__ import annotations

import importlib
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.engine.claude import guard_hook_settings
from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import dispatch, restart_guard
from slack_cli_agent.guard.pretool import plan_gate as pg

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
SYSTEM_PYTHON = Path("/usr/bin/python3")

EXPECTED_ORDER = [
    "turn_budget", "restart_guard", "install_guard", "scan_guard", "sleep_poll_guard", "wrapper_bypass_guard",
    "serial_read_guard", "plan_gate", "delegation_guard", "plan_steps", "repeat_guard", "browser_route_guard",
    "vendor_path_guard",
]
BASH_ONLY = set(EXPECTED_ORDER[:6])

RESTART = {"tool_name": "Bash", "session_id": "s1", "tool_input": {"command": "launchctl kickstart -k gui/501/x"}}


class TestSettings:
    def test_PreToolUse_는_모든_도구용_디스패처_하나다(self) -> None:
        groups = guard_hook_settings()["hooks"]["PreToolUse"]
        assert len(groups) == 1
        assert groups[0]["matcher"] == "*"
        assert [h["command"] for h in groups[0]["hooks"]] == [
            shlex.join([sys.executable, str(dispatch.HOOK_SCRIPT)]),
        ]

    def test_다른_훅_항목은_그대로다(self) -> None:
        hooks = guard_hook_settings()["hooks"]
        assert sorted(hooks) == ["PostToolUse", "PreToolUse", "Stop", "UserPromptSubmit"]
        assert "parallel_nudge.py" in hooks["PostToolUse"][0]["hooks"][0]["command"]
        assert "finish_hook.py" in hooks["Stop"][0]["hooks"][0]["command"]
        assert "plan_start.py" in hooks["UserPromptSubmit"][0]["hooks"][0]["command"]

    def test_가드_순서가_선언과_같다(self) -> None:
        assert [name for name, _, _ in dispatch.ORDER] == EXPECTED_ORDER
        assert [g.name for g in dispatch.guards()] == EXPECTED_ORDER
        assert {name for name, _, bash_only in dispatch.ORDER if bash_only} == BASH_ONLY

    @pytest.mark.parametrize(("name", "module"), [(n, m) for n, m, _ in dispatch.ORDER])
    def test_가드마다_같은_이름의_check_가_있다(self, name: str, module: str) -> None:
        loaded = importlib.import_module(module)
        assert name == loaded.NAME
        assert callable(loaded.check)


def _guard(name: str, result: hookkit.GuardResult | None, seen: list[str], bash_only: bool = False) -> hookkit.Guard:
    def check(call: hookkit.Call) -> hookkit.GuardResult | None:
        seen.append(name)
        return result

    return hookkit.Guard(name, check, bash_only)


def _boom(seen: list[str]) -> hookkit.Guard:
    def check(call: hookkit.Call) -> hookkit.GuardResult | None:
        seen.append("boom")
        raise RuntimeError("깨짐")

    return hookkit.Guard("boom", check)


def _log_lines(state: Path) -> list[dict[str, Any]]:
    path = state / hookkit.GUARD_LOG_FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _call(state: Path, tool: str = "Bash", **tool_input: Any) -> hookkit.Call:
    data = {"tool_name": tool, "session_id": "s1", "tool_input": tool_input}
    return hookkit.Call(data, {hookkit.STATE_DIR_ENV: str(state)})


LOG_FIELDS = {"time", "session", "guard", "tool", "decision", "reason"}


class TestRunGuards:
    def test_Bash_전용_가드는_다른_도구에서_돌지_않는다(self, tmp_path: Path) -> None:
        seen: list[str] = []
        guards = [_guard("b", hookkit.GuardResult(deny="막음"), seen, bash_only=True), _guard("a", None, seen)]
        assert hookkit.run_guards(guards, _call(tmp_path, "Read", file_path="/x")) is None
        assert seen == ["a"]

    def test_첫_거부에서_멈추고_뒤_가드는_돌지_않는다(self, tmp_path: Path) -> None:
        seen: list[str] = []
        guards = [
            _guard("a", None, seen),
            _guard("b", hookkit.GuardResult(deny="첫 거부"), seen),
            _guard("c", hookkit.GuardResult(deny="둘째 거부"), seen),
        ]
        reply = hookkit.run_guards(guards, _call(tmp_path, command="ls"))
        assert seen == ["a", "b"]
        assert reply == {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "첫 거부\n[가드: b]",
        }}
        assert [(x["guard"], x["decision"], x["reason"]) for x in _log_lines(tmp_path)] == [("b", "deny", "첫 거부")]

    def test_예외를_낸_가드는_건너뛰고_기록한다(self, tmp_path: Path) -> None:
        seen: list[str] = []
        guards = [_boom(seen), _guard("b", hookkit.GuardResult(deny="거부"), seen)]
        reply = hookkit.run_guards(guards, _call(tmp_path, command="ls"))
        assert seen == ["boom", "b"]
        assert reply is not None and reply["hookSpecificOutput"]["permissionDecision"] == "deny"
        lines = _log_lines(tmp_path)
        assert [(x["guard"], x["decision"]) for x in lines] == [("boom", "error"), ("b", "deny")]
        assert "RuntimeError" in lines[0]["reason"]

    def test_예외만_나면_통과시킨다(self, tmp_path: Path) -> None:
        assert hookkit.run_guards([_boom([])], _call(tmp_path, command="ls")) is None

    def test_불러오지_못한_가드도_건너뛴다(self, tmp_path: Path) -> None:
        guards = [hookkit.Guard("없음", dispatch._lazy("slack_cli_agent.guard.pretool.없는_가드"))]
        assert hookkit.run_guards(guards, _call(tmp_path, command="ls")) is None
        assert _log_lines(tmp_path)[0]["decision"] == "error"

    def test_기록_한_줄은_가드마다_같은_필드다(self, tmp_path: Path) -> None:
        seen: list[str] = []
        guards = [
            _boom(seen),
            _guard("ctx", hookkit.GuardResult(context="계획"), seen),
            _guard("no", hookkit.GuardResult(deny="거부"), seen),
        ]
        hookkit.run_guards(guards, _call(tmp_path, command="ls"))
        lines = _log_lines(tmp_path)
        assert [x["decision"] for x in lines] == ["error", "context", "deny"]
        for line in lines:
            extra = {"input_summary", "input_sha"} if line["decision"] == "deny" else set()
            assert set(line) == LOG_FIELDS | extra
            assert line["session"] == "s1" and line["tool"] == "Bash"

    def test_상태_디렉터리가_없으면_기록하지_않는다(self, tmp_path: Path) -> None:
        call = hookkit.Call({"tool_name": "Bash", "tool_input": {}}, {})
        reply = hookkit.run_guards([_guard("b", hookkit.GuardResult(deny="거부"), [])], call)
        assert reply is not None
        assert list(tmp_path.iterdir()) == []

    def test_주입한_맥락은_뒤_가드가_거부해도_함께_간다(self, tmp_path: Path) -> None:
        seen: list[str] = []
        guards = [
            _guard("plan", hookkit.GuardResult(context="[작업 순서] 계획"), seen),
            _guard("no", hookkit.GuardResult(deny="거부"), seen),
        ]
        out = hookkit.run_guards(guards, _call(tmp_path, "Read", file_path="/x"))
        assert out is not None
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert out["hookSpecificOutput"]["additionalContext"] == "[작업 순서] 계획"

    def test_재작성은_거부되면_버린다(self, tmp_path: Path) -> None:
        guards = [
            _guard("scan", hookkit.GuardResult(context="뺐다", updated_input={"command": "find -prune"}), []),
            _guard("no", hookkit.GuardResult(deny="거부"), []),
        ]
        out = hookkit.run_guards(guards, _call(tmp_path, command="find /"))
        assert out is not None
        assert "updatedInput" not in out["hookSpecificOutput"]
        assert "additionalContext" not in out["hookSpecificOutput"]

    def test_거부가_없으면_재작성과_맥락을_합친다(self, tmp_path: Path) -> None:
        guards = [
            _guard("scan", hookkit.GuardResult(context="뺐다", updated_input={"command": "find -prune"}), []),
            _guard("plan", hookkit.GuardResult(context="계획"), []),
        ]
        assert hookkit.run_guards(guards, _call(tmp_path, command="find /")) == {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": {"command": "find -prune"},
            "additionalContext": "뺐다\n\n계획",
        }}

    def test_뒤_가드는_원래_입력을_본다(self, tmp_path: Path) -> None:
        inputs: list[Any] = []

        def look(call: hookkit.Call) -> hookkit.GuardResult | None:
            inputs.append(call.tool_input)
            return None

        guards = [
            _guard("scan", hookkit.GuardResult(updated_input={"command": "바뀜"}), []),
            hookkit.Guard("look", look),
        ]
        hookkit.run_guards(guards, _call(tmp_path, command="원래"))
        assert inputs == [{"command": "원래"}]


class TestCallRecords:
    def test_한_번_읽어_나눠_쓰고_fresh_면_다시_읽는다(self, tmp_path: Path) -> None:
        transcript = tmp_path / "s.jsonl"
        transcript.write_text(json.dumps({"type": "user", "n": 1}) + "\n")
        call = hookkit.Call({"transcript_path": str(transcript)}, {})
        first = call.records()
        transcript.write_text(transcript.read_text() + json.dumps({"type": "user", "n": 2}) + "\n")
        assert call.records() is first and len(first) == 1
        assert len(call.records(fresh=True)) == 2
        assert len(call.records()) == 2
        call.forget_records()
        transcript.write_text(transcript.read_text() + json.dumps({"type": "user", "n": 3}) + "\n")
        assert len(call.records()) == 3


def _plan_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    transcript = str(tmp_path / "s.jsonl")
    Path(transcript).write_text("")
    pg.plan_path(transcript).write_text(json.dumps({
        "status": "ok", "type": "branch", "finished_at": time.time(),
        "branches": [{"goal": "주문 수", "source": "DB", "depends_on": [], "delegate": "none", "returns": "수치"}],
    }), encoding="utf-8")
    monkeypatch.setenv(pg.PLAN_GATE_ENV, "3")
    monkeypatch.setenv(hookkit.STATE_DIR_ENV, str(tmp_path))
    return transcript


class TestDispatchGuards:
    def test_계획을_주입한다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        transcript = _plan_turn(tmp_path, monkeypatch)
        data = {"tool_name": "Read", "tool_input": {"file_path": "/tmp/x"}, "transcript_path": transcript}
        out = hookkit.run_guards(dispatch.guards(), hookkit.Call(data))
        assert out is not None
        assert "permissionDecision" not in out["hookSpecificOutput"]
        assert out["hookSpecificOutput"]["additionalContext"].startswith(pg.INJECT_HEAD)
        assert [(x["guard"], x["decision"]) for x in _log_lines(tmp_path)] == [("plan_gate", "context")]

    def test_뒤_가드가_거부해도_계획이_실린다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        transcript = _plan_turn(tmp_path, monkeypatch)
        data = {
            "tool_name": "Grep", "tool_input": {"pattern": "x", "path": "/p/venv/lib/python3.14/site-packages"},
            "transcript_path": transcript,
        }
        out = hookkit.run_guards(dispatch.guards(), hookkit.Call(data))
        assert out is not None
        hook = out["hookSpecificOutput"]
        assert hook["permissionDecision"] == "deny"
        assert hook["permissionDecisionReason"].endswith("[가드: vendor_path_guard]")
        assert hook["additionalContext"].startswith(pg.INJECT_HEAD)
        assert pg.injected_path(transcript).exists()

    def test_앞_가드가_거부하면_계획을_소비하지_않는다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        transcript = _plan_turn(tmp_path, monkeypatch)
        # The guard reads these at import time; a bot-launched shell leaks its own service list.
        monkeypatch.setattr(restart_guard, "_SERVICES", [])
        data = {**RESTART, "transcript_path": transcript}
        out = hookkit.run_guards(dispatch.guards(), hookkit.Call(data))
        assert out is not None
        assert out["hookSpecificOutput"]["permissionDecisionReason"].endswith("[가드: restart_guard]")
        assert "additionalContext" not in out["hookSpecificOutput"]
        assert not pg.injected_path(transcript).exists()

    def test_계획_대기는_한_프로세스에서_한_번만_센다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        transcript = _plan_turn(tmp_path, monkeypatch)
        path = pg.plan_path(transcript)
        path.write_text(json.dumps({"status": "pending", "started_at": time.time()}))
        clock = [time.time()]

        def sleep(sec: float) -> None:
            clock[0] += sec

        call = hookkit.Call({"transcript_path": transcript})
        plan = {"status": "pending"}
        pg._wait_plan(path, plan, sleep, lambda: clock[0], call)
        waited = clock[0]
        pg._wait_plan(path, plan, sleep, lambda: clock[0], call)
        assert clock[0] == waited


def _run(python: str, payload: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/usr/bin/env", "-i", python, str(dispatch.HOOK_SCRIPT)],
        input=payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False),
        capture_output=True, text=True, timeout=30,
    )


PYTHONS = [
    pytest.param(sys.executable, id="venv"),
    pytest.param(
        str(SYSTEM_PYTHON), id="system",
        marks=pytest.mark.skipif(not SYSTEM_PYTHON.exists(), reason="/usr/bin/python3 가 없다"),
    ),
]


@pytest.mark.parametrize("python", PYTHONS)
class TestScript:
    def test_빈_환경에서도_거부를_낸다(self, python: str) -> None:
        proc = _run(python, RESTART)
        assert proc.returncode == 0, proc.stderr
        hook = json.loads(proc.stdout)["hookSpecificOutput"]
        assert hook["permissionDecision"] == "deny"
        assert hook["permissionDecisionReason"].endswith("[가드: restart_guard]")

    def test_걸리는_것이_없으면_아무것도_내지_않는다(self, python: str) -> None:
        proc = _run(python, {"tool_name": "Read", "tool_input": {"file_path": "/tmp/x"}})
        assert (proc.returncode, proc.stdout) == (0, "")

    def test_깨진_입력에도_실패하지_않는다(self, python: str) -> None:
        proc = _run(python, "not json")
        assert (proc.returncode, proc.stdout) == (0, "")


def test_단독_실행_가드도_같은_모양으로_답한다(tmp_path: Path) -> None:
    from slack_cli_agent.guard.pretool import restart_guard

    proc = subprocess.run(
        [sys.executable, str(restart_guard.HOOK_SCRIPT)], input=json.dumps(RESTART),
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "PYTHONPATH": str(SRC_ROOT), hookkit.STATE_DIR_ENV: str(tmp_path)},
    )
    hook = json.loads(proc.stdout)["hookSpecificOutput"]
    assert hook["permissionDecisionReason"].endswith("[가드: restart_guard]")
    assert [(x["guard"], x["decision"]) for x in _log_lines(tmp_path)] == [("restart_guard", "deny")]
