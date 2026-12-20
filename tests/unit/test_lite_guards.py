from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.core import pipeline_finish_review as finish_review_stage
from slack_cli_agent.core.pipeline_finish_review import FinishReviewStageMixin
from slack_cli_agent.guard import finish_hook, hookkit, lite
from slack_cli_agent.guard.pretool import dispatch, install_guard, lite_counter, main_direct_guard, plan_agent_gate

OPEN = {"SCA_LITE_OPEN": "1", "TURN_ID": "C1:1.1", "AGENT_DELEGATION": "lookup,handoff", "PLAN_GATE": "1"}


@pytest.fixture(autouse=True)
def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(lite.STATE_DIR_ENV, str(tmp_path / "state"))
    monkeypatch.delenv(lite.LITE_OPEN_ENV, raising=False)


@pytest.fixture
def transcript(tmp_path: Path) -> str:
    return str(tmp_path / "t.jsonl")


def _plan(transcript: str, **extra: Any) -> None:
    plan = {"type": "lite", "status": "ok", "started_at": time.time(), **extra}
    lite.plan_file(transcript).write_text(json.dumps(plan), encoding="utf-8")


def _saved(transcript: str) -> dict[str, Any]:
    return json.loads(lite.plan_file(transcript).read_text(encoding="utf-8"))


def _call(transcript: str, tool: str = "Read", env: dict[str, str] | None = None, **tool_input: Any) -> hookkit.Call:
    data = {"tool_name": tool, "tool_input": tool_input, "transcript_path": transcript}
    return hookkit.Call(data, OPEN if env is None else env)


def _run(transcript: str, tool: str = "Read", **tool_input: Any) -> hookkit.GuardResult | None:
    """One main call through the counter and then main_direct_guard, in dispatch order."""
    call = _call(transcript, tool, **tool_input)
    lite_counter.check(call)
    return main_direct_guard.check(call)


class TestCounter:
    def test_dispatch_runs_counter_before_main_direct_guard(self) -> None:
        names = [name for name, _module, _bash in dispatch.ORDER]
        assert names.index("lite_counter") < names.index("main_direct_guard")

    def test_counts_every_main_call(self, transcript: str) -> None:
        _plan(transcript)
        lite_counter.check(_call(transcript, "Read", file_path="a"))
        lite_counter.check(_call(transcript, "Grep", pattern="x"))
        assert lite.read_count("C1:1.1") == {"tool": 2, "worker": 0, "write": 0, "edit": 0}
        assert lite.is_lite(_saved(transcript))

    def test_third_tool_call_promotes_without_deny(self, transcript: str) -> None:
        _plan(transcript)
        for _ in range(2):
            assert lite_counter.check(_call(transcript)) is None
        assert lite_counter.check(_call(transcript)) is None
        saved = _saved(transcript)
        assert saved["type"] == "branch" and saved["status"] == "pending" and "3회째" in saved["lite_promoted"]

    def test_second_worker_promotes(self, transcript: str) -> None:
        _plan(transcript)
        lite_counter.check(_call(transcript, "Agent", subagent_type="lookup"))
        assert lite.is_lite(_saved(transcript))
        lite_counter.check(_call(transcript, "Agent", subagent_type="lookup"))
        assert "작업자 2번째" in _saved(transcript)["lite_promoted"]

    def test_planner_call_is_not_a_worker(self, transcript: str) -> None:
        _plan(transcript)
        lite_counter.check(_call(transcript, "Agent", subagent_type="planner"))
        lite_counter.check(_call(transcript, "Agent", subagent_type="lookup"))
        assert lite.read_count("C1:1.1")["worker"] == 1 and lite.is_lite(_saved(transcript))

    @pytest.mark.parametrize(
        ("tool", "tool_input"),
        [
            ("Edit", {"file_path": "a"}), ("Write", {"file_path": "a"}), ("NotebookEdit", {"notebook_path": "a"}),
            ("Bash", {"command": "git commit -m x"}), ("Bash", {"command": "git push"}),
            ("Bash", {"command": "echo hi > out.txt"}), ("Bash", {"command": "rm a"}), ("Bash", {"command": "mv a b"}),
        ],
    )
    def test_write_promotes(self, transcript: str, tool: str, tool_input: dict[str, Any]) -> None:
        _plan(transcript)
        lite_counter.check(_call(transcript, tool, **tool_input))
        assert _saved(transcript)["lite_promoted"] == "저장소 쓰기"
        assert lite.read_count("C1:1.1")["write"] == 1

    def test_elapsed_over_limit_promotes(self, transcript: str) -> None:
        _plan(transcript, started_at=time.time() - lite.LITE_ELAPSED_LIMIT_SEC - 5)
        lite_counter.check(_call(transcript))
        assert "초 초과" in _saved(transcript)["lite_promoted"]

    def test_worker_session_is_not_counted(self, transcript: str) -> None:
        _plan(transcript)
        call = _call(transcript)
        call.data["agent_id"] = "a1"
        lite_counter.check(call)
        assert lite.read_count("C1:1.1")["tool"] == 0

    def test_gate_closed_changes_nothing(self, transcript: str) -> None:
        _plan(transcript)
        for _ in range(4):
            lite_counter.check(_call(transcript, env={**OPEN, "SCA_LITE_OPEN": "0"}))
        assert lite.read_count("C1:1.1")["tool"] == 0 and lite.is_lite(_saved(transcript))


class TestMainDirectGuard:
    def test_allows_two_reads_then_denies_the_third(self, transcript: str) -> None:
        _plan(transcript)
        assert _run(transcript, "Read", file_path="a") is None
        assert _run(transcript, "Bash", command="git log -3 | head -5") is None
        third = _run(transcript, "Grep", pattern="x")
        assert third is not None and third.deny.startswith(main_direct_guard.MARKER)

    @pytest.mark.parametrize("tool", ["Read", "Grep", "Glob"])
    def test_read_tools_allowed(self, transcript: str, tool: str) -> None:
        _plan(transcript)
        assert _run(transcript, tool, pattern="x") is None

    @pytest.mark.parametrize(
        "command",
        [
            "echo x > f", "cat a | tee b", "ls && rm a", "git commit -m x", "gh pr merge 1", "ls; python3 x.py",
            "cat $(rm a)",
        ],
    )
    def test_write_or_unlisted_bash_denied(self, transcript: str, command: str) -> None:
        _plan(transcript)
        result = _run(transcript, "Bash", command=command)
        assert result is not None and result.deny.startswith(main_direct_guard.MARKER)

    @pytest.mark.parametrize(
        "command",
        ["ls -la", "git status", "git diff HEAD", "gh pr view 3", "gh pr checks 3", "jq . f.json", "wc -l a"],
    )
    def test_read_only_bash_allowed(self, transcript: str, command: str) -> None:
        _plan(transcript)
        assert _run(transcript, "Bash", command=command) is None

    def test_non_lite_plan_keeps_denying(self, transcript: str) -> None:
        _plan(transcript, type="branch")
        assert _run(transcript, "Read", file_path="a") is not None

    def test_gate_closed_keeps_denying(self, transcript: str) -> None:
        _plan(transcript)
        call = _call(transcript, env={**OPEN, "SCA_LITE_OPEN": "0"})
        assert main_direct_guard.check(call) is not None

    def test_promoted_plan_keeps_denying(self, transcript: str) -> None:
        _plan(transcript)
        lite.promote_state(transcript, "x")
        assert main_direct_guard.check(_call(transcript)) is not None


class TestPlanAgentGate:
    def test_lite_plan_passes_agent_call(self, transcript: str) -> None:
        _plan(transcript)
        assert plan_agent_gate.check(_call(transcript, "Agent", subagent_type="lookup")) is None

    def test_promoted_allows_only_planner(self, transcript: str) -> None:
        _plan(transcript)
        lite.promote_state(transcript, "x")
        denied = plan_agent_gate.check(_call(transcript, "Agent", subagent_type="lookup"))
        assert denied is not None and denied.deny.startswith(plan_agent_gate.MARKER)
        allowed = plan_agent_gate.check(_call(transcript, "Agent", subagent_type="planner", prompt="x"))
        assert allowed is not None and not allowed.deny

    def test_gate_closed_lite_plan_is_not_special(self, transcript: str) -> None:
        _plan(transcript, status="pending")
        env = {**OPEN, "SCA_LITE_OPEN": "0"}
        assert plan_agent_gate.check(_call(transcript, "Agent", env=env, subagent_type="lookup")) is not None


class TestFinishReview:
    def _run_stop(self, transcript: str, monkeypatch: pytest.MonkeyPatch, opened: bool, **plan: Any) -> bool:
        _plan(transcript, **plan)
        if opened:
            monkeypatch.setenv(lite.LITE_OPEN_ENV, "1")
        reached = {"review": False}

        def fake_review(*_a: Any, **_k: Any) -> list[Any]:
            reached["review"] = True
            return []

        monkeypatch.setattr(finish_hook, "review", fake_review)
        Path(transcript).write_text(
            json.dumps({"type": "user", "uuid": "u1", "message": {"role": "user", "content": "hi"}}) + "\n"
            + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "ok"}]}}) + "\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            json, "load", lambda _f: {"session_id": "s", "transcript_path": transcript},
        )
        finish_hook.main(["finish_hook"])
        return reached["review"]

    def test_lite_turn_skips_review_and_records_opened(self, transcript: str, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._run_stop(transcript, monkeypatch, opened=True) is False
        rows = [json.loads(x) for x in lite.shadow_path().read_text(encoding="utf-8").splitlines()]
        assert len(rows) == 1 and rows[0]["opened"] is True

    def test_promoted_turn_still_reviews(self, transcript: str, monkeypatch: pytest.MonkeyPatch) -> None:
        reached = self._run_stop(transcript, monkeypatch, opened=True, type="branch", lite_promoted="x")
        assert reached is True and not lite.shadow_path().exists()

    def test_gate_closed_reviews_and_records_shadow_only(
        self, transcript: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        reached = self._run_stop(transcript, monkeypatch, opened=False, type="branch", lite_shadow=True)
        assert reached is True
        rows = [json.loads(x) for x in lite.shadow_path().read_text(encoding="utf-8").splitlines()]
        assert rows[0]["opened"] is False

    def test_codex_review_skipped_only_for_unpromoted_lite(
        self, transcript: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        stage: Any = FinishReviewStageMixin()
        stage._plan_file = lambda _e, _s, _w: lite.plan_file(transcript)
        _plan(transcript)
        response = type("R", (), {"engine": "codex", "session_id": "s"})()
        request = type("Q", (), {"engine_env": {}})()
        turn: Any = type("T", (), {"workdir": None, "request": request})()
        monkeypatch.delenv(lite.LITE_OPEN_ENV, raising=False)
        stage._lite_open = False
        assert stage._lite_unpromoted(turn, response) is False
        request.engine_env = {lite.LITE_OPEN_ENV: "1"}
        assert stage._lite_unpromoted(turn, response) is True
        request.engine_env = {}
        stage._lite_open = True
        assert stage._lite_unpromoted(turn, response) is True
        lite.promote_state(transcript, "x")
        assert stage._lite_unpromoted(turn, response) is False

    def test_finish_reviewed_follows_setting_not_process_env(
        self, transcript: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv(lite.LITE_OPEN_ENV, raising=False)
        _plan(transcript)
        reviewed: list[bool] = []

        def fake_review(**_kw: Any) -> Any:
            reviewed.append(True)
            raise RuntimeError("stop")

        monkeypatch.setattr(finish_review_stage, "review_codex_turn", fake_review)
        stage: Any = FinishReviewStageMixin()
        stage._codex_review = type("S", (), {"items": lambda *_a: [], "timeout_sec": 10.0})()
        stage._plan_file = lambda _e, _s, _w: lite.plan_file(transcript)
        stage._monotonic = lambda: 0.0
        response = type("R", (), {
            "engine": "codex", "session_id": "s", "ok": True, "body": "answer",
        })()
        turn: Any = type("T", (), {
            "workdir": None, "start": 0.0, "mono_start": 0.0,
            "ctx": type("C", (), {"text": "q"})(),
            "request": type("Q", (), {"engine_env": {}, "review_knowledge": None})(),
        })()
        stage._lite_open = True
        assert stage._finish_reviewed(turn, response) is response and reviewed == []
        stage._lite_open = False
        assert stage._finish_reviewed(turn, response) is response and reviewed == [True]


def test_stats_split_by_opened(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    lite.shadow_record("a", True, 1, 10.0, path)
    lite.opened_record("b", 1, 20.0, path)
    lite.opened_record("c", 1, 30.0, path)
    stats = lite.shadow_stats(path)
    assert stats["elapsed_p50_opened"] == 25.0 and stats["elapsed_p50_shadow"] == 10.0


def test_install_guard_still_denies_in_lite(transcript: str) -> None:
    _plan(transcript)
    env = {**OPEN, "SCA_LITE_OPEN": "1"}
    call = hookkit.Call(
        {"tool_name": "Bash", "tool_input": {"command": "pip install requests"}, "transcript_path": transcript}, env,
    )
    result = install_guard.check(call)
    assert result is not None and result.deny


def _prestart_result(kind: str) -> dict[str, Any]:
    return {"status": "ok", "plan": {"type": kind, "done_when": [], "branches": []}, "elapsed_sec": 1.0}


def _settle_lite(transcript: str) -> tuple[str, dict[str, Any]]:
    from slack_cli_agent.guard import plan_prestart, plan_start

    started = time.time() - 1
    plan_start._write_json(plan_start.plan_path(transcript), {"status": "pending", "started_at": started})
    text = plan_prestart.settle(transcript, _prestart_result("lite"), delivery="prompt", wait_sec=0.0)
    return text, json.loads(plan_start.plan_path(transcript).read_text(encoding="utf-8"))


def test_prestart_lite_open_skips_planner(transcript: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(lite.LITE_OPEN_ENV, "1")
    text, record = _settle_lite(transcript)
    assert "planner 를 부르지 않는다" in text
    assert record["type"] == "lite" and abs(record["started_at"] - (time.time() - 1)) < 30


def test_prestart_lite_closed_keeps_shadow(transcript: str) -> None:
    text, record = _settle_lite(transcript)
    assert "lite 다" not in text
    assert record["type"] == "branch" and record["lite_shadow"] is True
