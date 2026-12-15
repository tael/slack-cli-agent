"""Default flow tests: FlowSection, guard/pretool/plan_gate, plan block removal,
serial_read_guard rejection text, and the pipeline PLAN_GATE setting."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.auth.principal import Principal, TrustLevel, TurnTier
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.markers import strip_control_tags, strip_plan_blocks
from slack_cli_agent.engine.claude import guard_hook_settings
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.guard import plan_agent as pa
from slack_cli_agent.guard import plan_start as ps
from slack_cli_agent.guard.pretool import plan_gate as pg
from slack_cli_agent.guard.pretool import serial_read_guard as srg
from slack_cli_agent.prompt.flow_sections import NO_WAIT_LINE, PLANNER_FIRST_LINE, FlowSection
from slack_cli_agent.prompt.library import PromptLibrary
from slack_cli_agent.prompt.sections import (
    FLOW_TIERS,
    CompositionContext,
    flow_applies,
)

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
_PRINCIPAL = Principal(user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)


def _ctx(**overrides: object) -> CompositionContext:
    base: dict[str, object] = {
        "principal": _PRINCIPAL,
        "library": PromptLibrary(Path("/does/not/exist")),
        "turn_tier": TurnTier.OWNER.value,
    }
    base.update(overrides)
    return CompositionContext(**base)  # type: ignore[arg-type]


class TestFlowSection:
    @pytest.mark.parametrize("tier", ["owner_trusted", "owner", "delegated", "operator", "operator_full"])
    def test_agent_included_in_opened_tier(self, tier: str) -> None:
        assert FlowSection().applies_to(_ctx(turn_tier=tier)) is True

    @pytest.mark.parametrize("tier", ["read", "bot", "airflow", "readonly", ""])
    def test_agent_absent_in_closed_tier(self, tier: str) -> None:
        assert FlowSection().applies_to(_ctx(turn_tier=tier)) is False

    @pytest.mark.parametrize("flag", ["postmortem", "debug_trace", "format_review", "watch_check"])
    def test_absent_in_the_review_turn(self, flag: str) -> None:
        assert FlowSection().applies_to(_ctx(**{flag: True})) is False

    def test_not_in_chat_channel(self) -> None:
        assert FlowSection().applies_to(_ctx(chat_level="active")) is False
        assert FlowSection().applies_to(_ctx(channel_mode="chat")) is False

    def test_absent_when_the_profile_turns_it_off(self) -> None:
        assert FlowSection(enabled=False).applies_to(_ctx()) is False

    def test_profile_config_default_is_on(self) -> None:
        settings = RuntimeSettings()
        assert settings.plan_flow is True
        assert settings.plan_gate_responses == 3
        assert RuntimeSettings().override({"plan_flow": False}).plan_flow is False

    def test_agent_mode_replaces_the_no_wait_line_with_the_planner_first_line(self) -> None:
        library = PromptLibrary(Path(__file__).resolve().parents[2] / "src/slack_cli_agent/assets/prompts")
        off = FlowSection().render(_ctx(delegation=True, library=library))
        on = FlowSection().render(_ctx(delegation=True, plan_agent=True, library=library))
        assert NO_WAIT_LINE in off and PLANNER_FIRST_LINE not in off
        assert PLANNER_FIRST_LINE in on and NO_WAIT_LINE not in on
        assert on.replace(PLANNER_FIRST_LINE, NO_WAIT_LINE) == off

    def test_planner_first_line_has_one_source_and_lets_short_requests_skip(self) -> None:
        assert PLANNER_FIRST_LINE is pa.PLANNER_FIRST_LINE
        assert "short" in PLANNER_FIRST_LINE and 'subagent_type="planner"' in PLANNER_FIRST_LINE

    def test_agent_mode_appends_the_planner_first_line_to_a_note_without_the_no_wait_line(
        self, tmp_path: Path,
    ) -> None:
        source = Path(__file__).resolve().parents[2] / "src/slack_cli_agent/assets/prompts"
        for item in source.iterdir():
            if item.is_file():
                (tmp_path / item.name).write_text(item.read_text(encoding="utf-8"), encoding="utf-8")
        note = tmp_path / "flow_note.md"
        note.write_text(note.read_text(encoding="utf-8").replace(NO_WAIT_LINE, ""), encoding="utf-8")
        library = PromptLibrary(tmp_path)
        off = FlowSection().render(_ctx(delegation=True, library=library))
        on = FlowSection().render(_ctx(delegation=True, plan_agent=True, library=library))
        assert PLANNER_FIRST_LINE not in off
        assert on.count(PLANNER_FIRST_LINE) == 1

    def test_contains_five_steps_plan_form_and_delegation(self) -> None:
        text = FlowSection().render(_ctx(delegation=True))
        for word in (
            "1. 재해석", "2. 플랜과 도구 결정", "3. 병렬 실행", "4. 결과 검증", "5. 응답 검증",
            "short", "branch", "explore",
        ):
            assert word in text
        assert "[작업 순서]" in text and "[계획 갱신]" in text
        assert "계획 확인 훅이 호출을 거부한다" not in text
        assert "갈래는 1-5개" in text
        assert 'Agent(subagent_type="lookup")' in text
        assert 'Agent(subagent_type="analyst")' in text
        for item in ("범위", "목표", "금지 조건", "반환 형식"):
            assert item in text

    def test_60_lines_or_fewer(self) -> None:
        assert len(FlowSection().render(_ctx(delegation=True)).splitlines()) <= 60

    def test_tier_set_and_verdict_are_the_same(self) -> None:
        assert {"owner", "operator", "delegated"} <= set(FLOW_TIERS)
        assert flow_applies("owner", chat=False) is True
        assert flow_applies("owner", chat=True) is False
        assert flow_applies("read", chat=False) is False




_PLAN = {
    "type": "branch",
    "branches": [
        {"goal": "어제 주문 수", "source": "DATAMART.ORDERS", "depends_on": [], "delegate": "none",
         "returns": "수치"},
        {"goal": "상점 목록", "source": "stores.csv", "depends_on": [], "delegate": "lookup",
         "returns": "목록"},
    ],
}


def _cli_result(plan: dict[str, Any] | None, **extra: Any) -> str:
    return json.dumps({"is_error": False, "structured_output": plan, "total_cost_usd": 0.001, **extra})


class TestPlannerParse:
    def test_the_plan_is_extracted_from_normal_output(self) -> None:
        status, plan = ps.parse(_cli_result(_PLAN))
        assert status == "ok" and plan is not None
        assert [b["goal"] for b in plan["branches"]] == ["어제 주문 수", "상점 목록"]

    def test_broken_output_is_bad_output(self) -> None:
        assert ps.parse("not json") == ("bad_output", None)
        assert ps.parse(_cli_result({"type": "모름", "branches": []})) == ("bad_output", None)
        assert ps.parse(_cli_result(None)) == ("bad_output", None)

    def test_cli_error_is_error_cli(self) -> None:
        assert ps.parse(json.dumps({"is_error": True}))[0] == "error:cli"

    def test_extracts_plan_also_from_event_array_output(self) -> None:
        # Operator settings with verbose: true survive even --setting-sources "", so the CLI emits an event array.
        result = json.loads(_cli_result(_PLAN))
        events = [{"type": "system", "subtype": "init"}, {"type": "assistant"}, {"type": "result", **result}]
        status, plan = ps.parse(json.dumps(events))
        assert status == "ok" and plan is not None
        assert plan["type"] == "branch"

    def test_array_without_result_event_is_bad_output(self) -> None:
        assert ps.parse(json.dumps([{"type": "system"}])) == ("bad_output", None)

    def test_a_cli_error_inside_an_array_is_error_cli(self) -> None:
        assert ps.parse(json.dumps([{"type": "result", "is_error": True}]))[0] == "error:cli"


class TestPlannerRun:
    def _prepare(self, tmp_path: Path) -> str:
        transcript = str(tmp_path / "s.jsonl")
        ps.prompt_path(transcript).write_text("요청", encoding="utf-8")
        return transcript

    def test_success_writes_ok_in_plan_file(self, tmp_path: Path) -> None:
        transcript = self._prepare(tmp_path)
        ok = subprocess.CompletedProcess([], 0, _cli_result(_PLAN), "")
        record = ps.run(transcript, caller=lambda *_: ok)
        saved = json.loads(ps.plan_path(transcript).read_text(encoding="utf-8"))
        assert record["status"] == saved["status"] == "ok"
        assert saved["type"] == "branch" and len(saved["branches"]) == 2
        assert not ps.prompt_path(transcript).exists()

    def test_timeout_is_left_as_timeout_and_no_plan_is_made(self, tmp_path: Path) -> None:
        transcript = self._prepare(tmp_path)

        def slow(*_: Any) -> Any:
            raise subprocess.TimeoutExpired("claude", 20)

        record = ps.run(transcript, caller=slow)
        assert record["status"] == "timeout"
        assert "branches" not in json.loads(ps.plan_path(transcript).read_text(encoding="utf-8"))

    def test_broken_json_is_left_as_bad_output(self, tmp_path: Path) -> None:
        transcript = self._prepare(tmp_path)
        bad = subprocess.CompletedProcess([], 0, "{oops", "")
        assert ps.run(transcript, caller=lambda *_: bad)["status"] == "bad_output"

    @pytest.mark.parametrize("text", ["서버 부하 관점으로 5why", "5 Why 로 봐줘", "장애 부검해줘",
                                      "근본 원인 찾아", "재발방지 대책", "RCA 정리"])
    def test_cause_analysis_request_that_is_short_asks_once_more(self, tmp_path: Path, text: str) -> None:
        transcript = str(tmp_path / "s.jsonl")
        ps.prompt_path(transcript).write_text(text, encoding="utf-8")
        short = subprocess.CompletedProcess([], 0, _cli_result({"type": "short", "branches": []}), "")
        ok = subprocess.CompletedProcess([], 0, _cli_result(_PLAN), "")
        prompts: list[str] = []

        def caller(prompt: str, *_: Any) -> Any:
            prompts.append(prompt)
            return short if len(prompts) == 1 else ok

        record = ps.run(transcript, caller=caller)
        assert len(prompts) == 2 and ps.RCA_RETRY_NOTE in prompts[1]
        assert record["type"] == "branch" and record["rca_retry"] is True

    def test_non_cause_analysis_short_is_not_asked_again(self, tmp_path: Path) -> None:
        transcript = self._prepare(tmp_path)
        short = subprocess.CompletedProcess([], 0, _cli_result({"type": "short", "branches": []}), "")
        calls: list[str] = []
        record = ps.run(transcript, caller=lambda p, *_: calls.append(p) or short)
        assert len(calls) == 1 and record["type"] == "short" and "rca_retry" not in record

    def test_planner_instruction_removes_cause_analysis_from_short(self) -> None:
        assert "5why" in ps.PLANNER_PROMPT and "항상 explore" in ps.PLANNER_PROMPT


class TestPlannerStart:
    def _data(self, tmp_path: Path, **extra: Any) -> dict[str, Any]:
        return {"transcript_path": str(tmp_path / "s.jsonl"), "prompt": "조회해 줘", **extra}

    def test_enabled_turn_deletes_old_request_files_and_runs_separated(self, tmp_path: Path, monkeypatch: Any) -> None:
        monkeypatch.setenv("PLAN_GATE", "3")
        monkeypatch.delenv("SCA_PLAN_NESTED", raising=False)
        monkeypatch.delenv("SCA_VERIFY_NESTED", raising=False)
        data = self._data(tmp_path)
        ps.injected_path(data["transcript_path"]).write_text("1")
        calls: list[tuple[list[str], dict[str, Any]]] = []
        assert ps.start(data, spawn=lambda cmd, **kw: calls.append((cmd, kw))) == "started"
        assert not ps.injected_path(data["transcript_path"]).exists()
        assert json.loads(ps.plan_path(data["transcript_path"]).read_text())["status"] == "pending"
        assert ps.prompt_path(data["transcript_path"]).read_text() == "조회해 줘"
        cmd, kw = calls[0]
        assert cmd[-2:] == ["--run", data["transcript_path"]]
        assert kw["start_new_session"] is True and kw["env"]["SCA_PLAN_NESTED"] == "1"

    @pytest.mark.parametrize("env", [{}, {"PLAN_GATE": "0"}, {"PLAN_GATE": "3", "SCA_PLAN_NESTED": "1"},
                                     {"PLAN_GATE": "3", "SCA_VERIFY_NESTED": "1"}])
    def test_does_not_run_when_off_or_on_a_nested_call(self, tmp_path: Path, monkeypatch: Any,
                                       env: dict[str, str]) -> None:
        for key in ("PLAN_GATE", "SCA_PLAN_NESTED", "SCA_VERIFY_NESTED"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        assert ps.start(self._data(tmp_path), spawn=lambda *a, **k: pytest.fail("spawned")) != "started"

    def test_hook_ends_right_away_without_output(self, tmp_path: Path) -> None:
        env = {**os.environ, "PYTHONPATH": str(SRC_ROOT), "PLAN_GATE": "0"}
        proc = subprocess.run([sys.executable, str(ps.HOOK_SCRIPT)], input=json.dumps(self._data(tmp_path)),
                              capture_output=True, text=True, env=env, timeout=15)
        assert proc.returncode == 0 and proc.stdout == ""


class TestPlannerSync:
    @pytest.fixture(autouse=True)
    def _on(self, monkeypatch: Any) -> None:
        for key in ("SCA_PLAN_NESTED", "SCA_VERIFY_NESTED"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("PLAN_GATE", "3")
        monkeypatch.setenv("AGENT_DELEGATION", "1")
        monkeypatch.setenv(ps.PLAN_SYNC_ENV, "1")

    def _data(self, tmp_path: Path) -> dict[str, Any]:
        return {"transcript_path": str(tmp_path / "s.jsonl"), "prompt": "조회해 줘"}

    def test_sync_mode_plans_with_a_short_restriction_without_detached_execution(self, tmp_path: Path) -> None:
        seen: list[float] = []
        verdict = ps.start(self._data(tmp_path), spawn=lambda *a, **k: pytest.fail("spawned"),
                           runner=lambda transcript, timeout: seen.append(timeout))
        assert verdict == "sync" and seen == [ps.SYNC_TIMEOUT_SEC]

    def test_hook_emits_the_plan_as_prompt_context_and_blocks_tool_time_injection(
            self, tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
        data = self._data(tmp_path)

        def fake_run(transcript: str, timeout: float) -> None:
            _write_plan(transcript, status="ok", **_PLAN)

        monkeypatch.setattr(ps, "run", fake_run)
        monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps(data)))
        assert ps.main(["plan_start.py"]) == 0
        out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
        assert out["hookEventName"] == "UserPromptSubmit"
        assert out["additionalContext"].startswith(pg.INJECT_HEAD)
        assert pg.decide({"transcript_path": data["transcript_path"], "tool_name": "Read"}) == ("already", "")

    def test_a_one_line_answer_plan_outputs_nothing(self, tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
        data = self._data(tmp_path)
        monkeypatch.setattr(ps, "run", lambda transcript, timeout: _write_plan(
            transcript, status="ok", type="short", branches=[]))
        monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps(data)))
        assert ps.main(["plan_start.py"]) == 0
        assert capsys.readouterr().out == ""

    def test_switch_resolution(self) -> None:
        assert ps.sync_enabled({}) is False
        assert ps.sync_enabled({ps.PLAN_SYNC_ENV: "0"}) is False
        assert ps.sync_enabled({ps.PLAN_SYNC_ENV: "1"}) is True


def _write_plan(transcript: str, **plan: Any) -> None:
    ps.plan_path(transcript).write_text(json.dumps({"finished_at": time.time(), **plan}), encoding="utf-8")


class TestPlanGateInject:
    @pytest.fixture(autouse=True)
    def _on(self, monkeypatch: Any) -> None:
        monkeypatch.setenv("PLAN_GATE", "3")
        monkeypatch.setenv("AGENT_DELEGATION", "1")

    def _call(self, tmp_path: Path, **extra: Any) -> dict[str, Any]:
        return {"transcript_path": str(tmp_path / "s.jsonl"), "tool_use_id": "t1", "tool_name": "Read", **extra}

    def test_injects_once_when_plan_is_ready(self, tmp_path: Path) -> None:
        call = self._call(tmp_path)
        _write_plan(call["transcript_path"], status="ok", **_PLAN)
        verdict, context = pg.decide(call)
        assert verdict == "inject"
        assert context.startswith(pg.INJECT_HEAD)
        assert "1. 목표 : 어제 주문 수" in context and "위임 : lookup" in context
        assert "훅을 언급하지 않는다" in context
        assert pg.decide(call) == ("already", "")

    def test_does_nothing_when_plan_absent_or_in_progress(self, tmp_path: Path) -> None:
        call = self._call(tmp_path)
        assert pg.decide(call)[0] == "no_plan"
        _write_plan(call["transcript_path"], status="pending")
        assert pg.decide(call)[0] == "pending"

    def test_failed_plan_and_short_answer_are_not_injected(self, tmp_path: Path) -> None:
        call = self._call(tmp_path)
        _write_plan(call["transcript_path"], status="timeout")
        assert pg.decide(call)[0] == "plan_failed"
        _write_plan(call["transcript_path"], status="ok", type="short", branches=[])
        assert pg.decide(call)[0] == "short"

    def test_old_plan_is_ignored(self, tmp_path: Path) -> None:
        call = self._call(tmp_path)
        ps.plan_path(call["transcript_path"]).write_text(
            json.dumps({"status": "ok", "finished_at": time.time() - 7200, **_PLAN}), encoding="utf-8")
        assert pg.decide(call)[0] == "no_plan"

    def test_skips_worker_call(self, tmp_path: Path) -> None:
        call = self._call(tmp_path, agent_id="a1")
        _write_plan(call["transcript_path"], status="ok", **_PLAN)
        assert pg.decide(call)[0] == "subagent"

    def test_when_off_it_does_nothing(self, tmp_path: Path, monkeypatch: Any) -> None:
        monkeypatch.delenv("PLAN_GATE")
        call = self._call(tmp_path)
        _write_plan(call["transcript_path"], status="ok", **_PLAN)
        assert pg.decide(call)[0] == "off"

    def test_environment_value_resolution(self) -> None:
        assert pg.threshold_from_env({}) == 0
        assert pg.threshold_from_env({"PLAN_GATE": ""}) == 0
        assert pg.threshold_from_env({"PLAN_GATE": "x"}) == 0
        assert pg.threshold_from_env({"PLAN_GATE": "3"}) == 3


_PARALLEL_PLAN = {
    "type": "explore",
    "branches": [
        {"goal": "환율", "source": "open.er-api.com", "depends_on": [], "delegate": "lookup", "returns": "수치"},
        {"goal": "메모 검색", "source": "Apple Notes", "depends_on": [], "delegate": "analyst", "returns": "목록"},
        {"goal": "요약", "source": "앞 결과", "depends_on": [1, 2], "delegate": "lookup", "returns": "문단"},
        {"goal": "일정", "source": "캘린더", "depends_on": [], "delegate": "none", "returns": "목록"},
    ],
}


class TestPlanGateForceParallel:
    def test_writes_call_shape_when_two_or_more_independent_delegation_branches(self) -> None:
        text = pg.render(_PARALLEL_PLAN, delegation=True, force_parallel=True)
        assert pg.FORCE_PARALLEL_HEAD in text
        assert (
            'Agent(subagent_type="lookup", prompt="범위: open.er-api.com / 목표: 환율 / '
            '금지: 외부 쓰기 금지 / 반환: 수치 (항목당 한 줄)")'
        ) in text
        assert 'Agent(subagent_type="analyst", prompt="범위: ' in text
        assert "목표: 요약" not in text.split(pg.FORCE_PARALLEL_HEAD)[1]
        assert 'Agent(subagent_type="handoff", prompt="범위: 캘린더 / 목표: 일정' in text
        assert text.endswith(pg.INJECT_TAIL_END)

    def test_no_forced_paragraph_when_only_one_independent_branch(self) -> None:
        single = {**_PLAN, "branches": _PLAN["branches"][1:]}
        assert pg.FORCE_PARALLEL_HEAD not in pg.render(single, delegation=True, force_parallel=True)

    def test_no_forced_paragraph_when_switch_or_delegation_is_off(self) -> None:
        assert pg.FORCE_PARALLEL_HEAD not in pg.render(_PARALLEL_PLAN, delegation=True, force_parallel=False)
        assert pg.FORCE_PARALLEL_HEAD not in pg.render(_PARALLEL_PLAN, delegation=False, force_parallel=True)

    def test_decide_reads_switch_from_env_value(self, tmp_path: Path, monkeypatch: Any) -> None:
        monkeypatch.setenv("PLAN_GATE", "3")
        monkeypatch.setenv("AGENT_DELEGATION", "1")
        monkeypatch.setenv(pg.FORCE_PARALLEL_ENV, "1")
        call = {"transcript_path": str(tmp_path / "s.jsonl"), "tool_use_id": "t1", "tool_name": "Read"}
        _write_plan(call["transcript_path"], status="ok", **_PARALLEL_PLAN)
        verdict, context = pg.decide(call)
        assert verdict == "inject" and pg.FORCE_PARALLEL_HEAD in context

    def test_environment_value_resolution(self) -> None:
        assert pg.force_parallel_from_env({}) is False
        assert pg.force_parallel_from_env({pg.FORCE_PARALLEL_ENV: "0"}) is False
        assert pg.force_parallel_from_env({pg.FORCE_PARALLEL_ENV: "1"}) is True


def _run_hook(transcript: str, env_value: str | None) -> tuple[dict[str, Any] | None, int]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env.pop("PLAN_GATE", None)
    if env_value is not None:
        env["PLAN_GATE"] = env_value
    payload = {"hook_event_name": "PreToolUse", "transcript_path": transcript, "tool_use_id": "t1",
               "tool_name": "Read", "tool_input": {"file_path": "/x"}}
    proc = subprocess.run([sys.executable, str(pg.HOOK_SCRIPT)], input=json.dumps(payload),
                          capture_output=True, text=True, env=env, timeout=15)
    out = proc.stdout.strip()
    return (json.loads(out) if out else None), proc.returncode


class TestPlanGateHook:
    def test_injection_is_emitted_only_as_additionalcontext_and_does_not_reject(self, tmp_path: Path) -> None:
        transcript = str(tmp_path / "s.jsonl")
        _write_plan(transcript, status="ok", **_PLAN)
        result, code = _run_hook(transcript, "3")
        assert code == 0 and result is not None
        out = result["hookSpecificOutput"]
        assert out["hookEventName"] == "PreToolUse"
        assert "permissionDecision" not in out
        assert out["additionalContext"].startswith(pg.INJECT_HEAD)

    def test_does_nothing_without_plan_gate(self, tmp_path: Path) -> None:
        transcript = str(tmp_path / "s.jsonl")
        _write_plan(transcript, status="ok", **_PLAN)
        assert _run_hook(transcript, None) == (None, 0)

    def test_does_not_fail_on_broken_input(self) -> None:
        proc = subprocess.run([sys.executable, str(pg.HOOK_SCRIPT)], input="not json",
                              capture_output=True, text=True, timeout=15,
                              env={**os.environ, "PLAN_GATE": "3"})
        assert proc.returncode == 0 and proc.stdout == ""

    def test_registered_in_engine_default_hook(self) -> None:
        from slack_cli_agent.guard.pretool import dispatch

        hooks = guard_hook_settings()["hooks"]
        assert [g["matcher"] for g in hooks["PreToolUse"]] == ["*"]
        assert (pg.NAME, pg.__name__, False) in dispatch.ORDER
        assert any("plan_start.py" in h["command"] for g in hooks["UserPromptSubmit"] for h in g["hooks"])

    def test_is_in_engine_environment_allowlist(self) -> None:
        assert pg.PLAN_GATE_ENV in ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS
        assert ps.PLAN_MODEL_ENV in ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS




def test_consecutive_lookup_rejection_phrase_guides_plan_update_and_delegation() -> None:
    reason = srg.build_reason(6, delegation=True)
    assert reason.startswith(srg.MARKER)
    assert "[계획 갱신]" in reason
    assert 'Agent(subagent_type="lookup")' in reason
    assert "같은 호출을 그대로 다시 불러라" in reason




class TestPlanBlockStrip:
    def test_strips_plan_block_from_final_body(self) -> None:
        body = "[계획]\n1. 목표 : a / 원천 : b\n2. 목표 : c\n\n결론 : 3건이다."
        text, dropped = strip_control_tags(body)
        assert text == "결론 : 3건이다."
        assert dropped == ["[계획]"]

    def test_also_strips_plan_update_block(self) -> None:
        text, dropped = strip_plan_blocks("앞 문단\n[계획 갱신]\n- 3. 목표 : x\n뒷 문단")
        assert text == "앞 문단\n뒷 문단"
        assert dropped == ["[계획 갱신]"]

    def test_example_in_code_block_is_kept(self) -> None:
        body = "형식 예시\n```\n[계획]\n1. 목표 : x\n```"
        assert strip_control_tags(body) == (body, [])

    def test_a_mention_inside_a_sentence_is_kept(self) -> None:
        body = "계획 블록은 `[계획]` 으로 시작한다."
        assert strip_control_tags(body) == (body, [])

    def test_stripped_together_with_other_markers(self) -> None:
        text, dropped = strip_control_tags("[계획]\n1. a\n본문\n[[ASK]]")
        assert text == "본문"
        assert dropped == ["[계획]", "[[ASK]]"]




class TestPipelinePlanGateEnv:
    def _pipeline(self, tmp_path: Path, responses: int) -> Any:
        from test_pipeline import build_pipeline, ok_response

        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline._plan_gate_responses = responses
        return pipeline, deps

    def test_carries_only_in_the_tier_where_the_flow_applies(self, tmp_path: Path) -> None:
        from slack_cli_agent.config.channel import ChannelConfig

        pipeline, _ = self._pipeline(tmp_path, 3)
        work = ChannelConfig("C1")
        assert pipeline._plan_gate_env("owner", work) == {"PLAN_GATE": "3"}
        assert pipeline._plan_gate_env("operator", None) == {"PLAN_GATE": "3"}
        assert pipeline._plan_gate_env("read", work) == {}
        assert pipeline._plan_gate_env("bot", work) == {}
        assert pipeline._plan_gate_env("owner", ChannelConfig("C1", chat="active")) == {}
        assert pipeline._plan_gate_env("owner", ChannelConfig("C1", mode="chat")) == {}

    def test_0_means_not_loaded(self, tmp_path: Path) -> None:
        pipeline, _ = self._pipeline(tmp_path, 0)
        assert pipeline._plan_gate_env("owner", None) == {}

    @pytest.mark.parametrize(("user", "expected"), [("UOWNER", True), ("U2", False)])
    def test_reflected_in_request_engine_environment(self, tmp_path: Path, user: str, expected: bool) -> None:
        from test_pipeline import make_ctx

        pipeline, deps = self._pipeline(tmp_path, 3)
        pipeline.handle(make_ctx(channel="C1", user=user))
        call = deps["runner"].calls[0]
        assert ("PLAN_GATE" in call.engine_env) is expected


class TestDoneWhen:
    def test_done_condition_goes_into_guidance_with_comparison_instruction(self) -> None:
        from slack_cli_agent.guard.pretool import plan_gate

        text = plan_gate.render({"type": "branch", "done_when": ["수치 확인", "원천 표기"], "branches": []})
        assert "완료 조건 : 수치 확인 / 원천 표기" in text
        assert "조회해 확정한다" in text

    def test_no_done_condition_leaves_guidance_unchanged(self) -> None:
        from slack_cli_agent.guard.pretool import plan_gate

        text = plan_gate.render({"type": "branch", "branches": []})
        assert "완료 조건" not in text

    def test_done_when_is_optional_in_the_schema(self) -> None:
        schema = ps.schema(False)
        assert "done_when" in schema["properties"] and "done_when" not in schema["required"]
