"""Planner subagent hooks: start() without a spawn, the PreToolUse gate, and the
PostToolUse / PostToolUseFailure result handlers."""

from __future__ import annotations

import io
import json
import re
import time
from pathlib import Path
from typing import Any

import pytest
from test_plan_agent import PLAN

from slack_cli_agent.engine.guard_hooks import guard_hook_settings, plan_agent_hook_settings
from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard import plan_agent as pa
from slack_cli_agent.guard import plan_start as ps
from slack_cli_agent.guard.posttool import plan_agent_result as par
from slack_cli_agent.guard.pretool import dispatch
from slack_cli_agent.guard.pretool import plan_agent_gate as gate
from slack_cli_agent.guard.pretool import plan_gate as pg

REQUEST = "세 가지를 알려줘"
CONTEXT = "[10:00 사용자] 앞 대화"
PLANNER_INPUT = {"subagent_type": "planner", "description": "계획", "prompt": REQUEST}
WORKER_INPUT = {"subagent_type": "lookup", "prompt": "x"}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (ps.WORKFLOWS_ENV, ps.REFINE_ENV, ps.STEPS_ENV, ps.INTAKE_SCHEMA_ENV, "SCA_STATE_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PLAN_GATE", "3")
    monkeypatch.setenv("AGENT_DELEGATION", "lookup,analyst")
    monkeypatch.setenv(ps.INTAKE_ENV, "1")
    monkeypatch.setenv(ps.INTAKE_SCHEMA_ENV, "2")


@pytest.fixture
def transcript(tmp_path: Path) -> str:
    return str(tmp_path / "s.jsonl")


def _pending(transcript: str, context: str = CONTEXT) -> None:
    Path(transcript).parent.mkdir(parents=True, exist_ok=True)
    ps.prompt_path(transcript).write_text(REQUEST, encoding="utf-8")
    if context:
        ps.context_path(transcript).write_text(context, encoding="utf-8")
    ps.plan_path(transcript).write_text(json.dumps({"status": "pending", "started_at": time.time()}))


def _failed(transcript: str, status: str) -> None:
    now = time.time()
    ps.plan_path(transcript).write_text(json.dumps({"status": status, "started_at": now, "finished_at": now}))


def _canonical(context: str = CONTEXT) -> str:
    return f"{REQUEST}\n\n[직전 대화 : 참고용이며 요청이 아니다]\n{context}\n"


def _record(transcript: str) -> dict[str, Any]:
    return json.loads(ps.plan_path(transcript).read_text(encoding="utf-8"))


def _call(transcript: str, tool: str = "Read", tool_input: dict[str, Any] | None = None, **extra: Any) -> hookkit.Call:
    data = {"transcript_path": transcript, "tool_name": tool, "tool_input": tool_input or {}, **extra}
    return hookkit.Call(data)


def _response(text: str) -> dict[str, Any]:
    return {
        "status": "completed", "prompt": "plan", "agentId": "a1", "totalDurationMs": 2700,
        "content": [{"type": "text", "text": text}], "totalTokens": 10,
    }


def _post(transcript: str, text: str, prompt: str | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "hook_event_name": "PostToolUse", "transcript_path": transcript, "tool_name": "Agent",
        "tool_input": {**PLANNER_INPUT, "prompt": _canonical() if prompt is None else prompt},
        "tool_response": _response(text), **extra,
    }


class TestStart:
    def test_non_delegating_turn_writes_no_plan(self, transcript: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("AGENT_DELEGATION")
        assert ps.start({"transcript_path": transcript, "prompt": REQUEST}) == "off"
        assert not ps.plan_path(transcript).exists()

    def test_start_writes_inputs_and_a_pending_plan(self, transcript: str) -> None:
        data = {"transcript_path": transcript, "prompt": REQUEST}
        assert ps.start(data) == "agent"
        assert _record(transcript)["status"] == "pending" and "agent" not in _record(transcript)
        assert pa.recorded_status(_record(transcript)) == "short"
        assert ps.prompt_path(transcript).read_text(encoding="utf-8") == REQUEST

    def test_background_notification_does_not_restart_a_settled_plan(self, transcript: str) -> None:
        _pending(transcript)
        ps.plan_path(transcript).write_text(json.dumps({"status": "ok", "finished_at": time.time()}))
        data = {"transcript_path": transcript, "prompt": "<task-notification>\n<task-id>a</task-id>"}
        assert ps.start(data) == "notification"
        assert _record(transcript)["status"] == "ok" and ps.prompt_path(transcript).read_text() == REQUEST

    def test_the_planner_line_goes_next_to_the_request(
        self, transcript: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"transcript_path": transcript, "prompt": REQUEST})))
        ps.main(["plan_start.py"])
        out = json.loads(capsys.readouterr().out)
        assert pa.PLANNER_FIRST_LINE.strip() in out["hookSpecificOutput"]["additionalContext"]

    def test_a_still_pending_plan_reads_as_short_whatever_the_file_holds(self) -> None:
        assert pa.recorded_status({"status": "pending"}) == "short"
        assert pa.recorded_status({"status": "ok"}) == "ok"
        assert pa.recorded_status({}) == "unknown"


class TestAgentMode:
    @pytest.mark.parametrize(("env", "expected"), [
        ({"PLAN_GATE": "3", "AGENT_DELEGATION": "lookup"}, True),
        ({"PLAN_GATE": "3", "AGENT_DELEGATION": "1"}, True),
        ({"PLAN_GATE": "3"}, False),
        ({"PLAN_GATE": "3", "AGENT_DELEGATION": "0"}, False),
        ({"PLAN_GATE": "0", "AGENT_DELEGATION": "1"}, False),
        ({"AGENT_DELEGATION": "1"}, False),
        ({}, False),
        ({"PLAN_GATE": "3", "AGENT_DELEGATION": "1", "SCA_VERIFY_NESTED": "1"}, False),
    ])
    def test_flow_on_and_turn_can_delegate(self, env: dict[str, str], expected: bool) -> None:
        assert pa.agent_mode(env) is expected


class TestGate:
    def test_worker_before_the_planner_is_denied_on_a_delegating_turn(self, transcript: str) -> None:
        _pending(transcript)
        for tool in ("Agent", "Task"):
            result = gate.check(_call(transcript, tool, dict(WORKER_INPUT)))
            assert result is not None and result.deny.startswith(gate.MARKER)
        assert _record(transcript)["status"] == "pending"

    def test_worker_before_the_planner_is_denied_with_the_exact_call(self, transcript: str) -> None:
        _pending(transcript)
        result = gate.check(_call(transcript, "Agent", dict(WORKER_INPUT)))
        assert result is not None and 'Agent(subagent_type="planner"' in result.deny
        assert 'prompt="plan"' not in result.deny
        assert result.deny.startswith(gate.MARKER)

    def test_first_lookup_skips_the_plan_and_goes_through(self, transcript: str) -> None:
        _pending(transcript)
        assert gate.check(_call(transcript, "Read")) is None
        record = _record(transcript)
        assert record["status"] == "skipped" and record["started_at"] > 0 and record["finished_at"] > 0
        assert ps.prompt_path(transcript).exists() and ps.context_path(transcript).exists()

    def test_the_three_planner_call_strings_carry_a_description(self) -> None:
        from slack_cli_agent.guard import plan_prestart as pp

        for text in (pa.PLANNER_FIRST_LINE, pp.PRESTART_FIRST_LINE, gate.PLANNER_CALL):
            assert f'description="{pa.PLANNER_CALL_DESCRIPTION}"' in text
        assert pa.PLANNER_CALL_DESCRIPTION == "계획"

    @pytest.mark.parametrize("status", ["error:agent", "error:ValueError", "bad_output", "bad_input"])
    def test_planner_recall_after_a_failure_is_allowed_once_then_denied(self, transcript: str, status: str) -> None:
        _pending(transcript)
        _failed(transcript, status)
        first = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert first is not None and first.updated_input is not None and not first.deny
        assert _record(transcript)["status"] == "pending" and _record(transcript)["replanned"] == 1
        par.handle(_post(transcript, "계획을 못 만들겠다"))
        failed = _record(transcript)
        assert failed["status"] == "bad_output" and failed["replanned"] == 1
        second = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert second is not None and second.deny.startswith(gate.RETRY_MARKER)
        assert "직접 처리" in second.deny
        assert _record(transcript)["status"] == "bad_output"

    def test_a_retry_that_succeeds_settles_the_plan(self, transcript: str) -> None:
        _pending(transcript)
        _failed(transcript, "error:agent")
        assert gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT))) is not None
        par.handle(_post(transcript, json.dumps(PLAN)))
        assert _record(transcript)["status"] == "ok"

    def test_worker_call_after_a_failed_plan_is_not_a_retry(self, transcript: str) -> None:
        _pending(transcript)
        _failed(transcript, "bad_output")
        assert gate.check(_call(transcript, "Agent", dict(WORKER_INPUT))) is None
        assert "replanned" not in _record(transcript)

    def test_worker_after_a_skip_is_still_denied(self, transcript: str) -> None:
        _pending(transcript)
        gate.check(_call(transcript, "Bash"))
        assert gate.check(_call(transcript, "Task", dict(WORKER_INPUT))) is not None

    def test_planner_after_a_skip_keeps_the_main_prompt(self, transcript: str) -> None:
        _pending(transcript)
        gate.check(_call(transcript, "Bash"))
        result = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert result is not None and result.updated_input is not None
        assert result.updated_input["prompt"] == REQUEST

    def test_skipped_plan_reads_as_settled_for_plan_gate(self, transcript: str) -> None:
        _pending(transcript)
        gate.check(_call(transcript, "Read"))
        assert pg.decide({"transcript_path": transcript})[0] == "plan_failed"

    def test_planner_call_keeps_the_main_prompt(self, transcript: str) -> None:
        _pending(transcript)
        tool_input = {**PLANNER_INPUT, "prompt": "메인이 쓴 요청", "run_in_background": True, "extra": 1}
        result = gate.check(_call(transcript, "Agent", tool_input))
        assert result is not None and not result.deny and result.updated_input is not None
        assert result.updated_input["prompt"] == "메인이 쓴 요청"
        assert result.updated_input["extra"] == 1 and result.updated_input["run_in_background"] is False

    def test_foreground_is_forced_even_when_the_key_is_absent(self, transcript: str) -> None:
        _pending(transcript)
        result = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert result is not None and result.updated_input is not None
        assert result.updated_input["run_in_background"] is False

    def test_foreground_is_forced_without_the_request_file(self, transcript: str) -> None:
        _pending(transcript)
        ps.prompt_path(transcript).unlink()
        result = gate.check(_call(transcript, "Agent", {**PLANNER_INPUT, "run_in_background": True}))
        assert result is not None and result.updated_input is not None
        assert result.updated_input["run_in_background"] is False

    def test_subagent_calls_are_skipped(self, transcript: str) -> None:
        _pending(transcript)
        assert gate.check(_call(transcript, "Read", agent_id="a1")) is None

    def test_off_without_the_env(self, transcript: str, monkeypatch: pytest.MonkeyPatch) -> None:
        _pending(transcript)
        monkeypatch.delenv("AGENT_DELEGATION")
        assert gate.check(_call(transcript, "Read")) is None

    def test_settled_plan_is_not_gated(self, transcript: str) -> None:
        _pending(transcript)
        ps.plan_path(transcript).write_text(json.dumps({"status": "ok", "finished_at": time.time()}))
        assert gate.check(_call(transcript, "Read")) is None

    def _denied_responses(self, transcript: str, count: int) -> None:
        records: list[dict[str, Any]] = [{"type": "user", "message": {"role": "user", "content": "요청"}}]
        for i in range(count):
            ids = [f"t{i}a", f"t{i}b"]
            records.append({"type": "assistant", "message": {"id": f"m{i}", "content": [
                {"type": "tool_use", "id": tid, "name": "Agent", "input": WORKER_INPUT} for tid in ids
            ]}})
            records.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": tid, "content": gate.MARKER + " 거부"} for tid in ids
            ]}})
        Path(transcript).write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")

    def test_parallel_calls_in_one_response_count_once(self, transcript: str, monkeypatch: pytest.MonkeyPatch) -> None:
        _pending(transcript)
        self._denied_responses(transcript, gate.MAX_DENIED_RESPONSES - 1)
        assert gate.check(_call(transcript, "Agent", dict(WORKER_INPUT))) is not None

    def test_escape_after_the_denied_response_cap(self, transcript: str, tmp_path: Path) -> None:
        _pending(transcript)
        self._denied_responses(transcript, gate.MAX_DENIED_RESPONSES)
        call = hookkit.Call({"transcript_path": transcript, "tool_name": "Agent", "tool_input": dict(WORKER_INPUT)},
                            env={"SCA_STATE_DIR": str(tmp_path), "PLAN_GATE": "3", "AGENT_DELEGATION": "lookup"})
        assert gate.check(call) is None
        log = (tmp_path / hookkit.GUARD_LOG_FILE).read_text(encoding="utf-8")
        assert "escape" in log and gate.NAME in log
        assert _record(transcript)["status"] == "skipped"


class TestDispatcher:
    def test_order_puts_the_gate_before_plan_gate(self) -> None:
        names = [name for name, _, _ in dispatch.ORDER]
        assert names.index("plan_agent_gate") == names.index("plan_gate") - 1

    def test_planner_call_passes_every_guard_and_is_rewritten(self, transcript: str) -> None:
        _pending(transcript)
        reply = hookkit.run_guards(dispatch.guards(), _call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert reply is not None
        out = reply["hookSpecificOutput"]
        assert out["updatedInput"]["prompt"] == REQUEST and "permissionDecision" not in out

    def test_worker_before_the_planner_is_denied(self, transcript: str) -> None:
        _pending(transcript)
        reply = hookkit.run_guards(dispatch.guards(), _call(transcript, "Agent", dict(WORKER_INPUT)))
        assert reply is not None and reply["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert gate.MARKER in reply["hookSpecificOutput"]["permissionDecisionReason"]
        assert _record(transcript)["status"] == "pending"

    def test_main_read_is_denied_and_leaves_the_plan_pending(self, transcript: str) -> None:
        _pending(transcript)
        reply = hookkit.run_guards(dispatch.guards(), _call(transcript, "Read", {"file_path": "/x"}))
        assert reply is not None and reply["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert _record(transcript)["status"] == "pending"

    def test_off_leaves_the_old_behavior(self, transcript: str, monkeypatch: pytest.MonkeyPatch) -> None:
        _pending(transcript)
        monkeypatch.delenv("AGENT_DELEGATION")
        call = _call(transcript, "Read", {"file_path": "/x"})
        reply = hookkit.run_guards(dispatch.guards(), call)
        assert reply is None

    def test_a_pending_plan_is_not_waited_for(self, transcript: str) -> None:
        _pending(transcript)
        assert pg.decide({"transcript_path": transcript}) == ("pending", "")


class TestResult:
    def test_ok_plan_is_settled_recorded_and_injected(self, transcript: str) -> None:
        _pending(transcript)
        out = par.handle(_post(transcript, json.dumps(PLAN)))
        record = _record(transcript)
        expected: dict[str, Any] = {}
        ps.settle_plan(
            json.loads(json.dumps(PLAN)), expected, transcript="/nonexistent/x", request=REQUEST, context=CONTEXT,
            candidates={}, mode="", intake=True,
        )
        assert record["status"] == "ok" and record["model"] == "haiku" and record["source"] == "agent"
        assert record["elapsed_sec"] == 2.7 and record["finished_at"] > 0
        assert {k: v for k, v in record.items() if k in expected} == expected
        assert not ps.prompt_path(transcript).exists() and not ps.context_path(transcript).exists()
        assert pg.injected_path(transcript).exists()
        assert out is not None
        specific = out["hookSpecificOutput"]
        assert specific["hookEventName"] == "PostToolUse"
        assert specific["additionalContext"].startswith(pg.INJECT_HEAD)
        updated = specific["updatedToolOutput"]
        assert updated["content"][0]["text"] == par.DONE_TEXT
        assert updated["agentId"] == "a1" and updated["totalDurationMs"] == 2700

    def test_planner_result_after_a_skip_is_settled(self, transcript: str) -> None:
        _pending(transcript)
        gate.check(_call(transcript, "Bash"))
        out = par.handle(_post(transcript, json.dumps(PLAN)))
        assert _record(transcript)["status"] == "ok" and out is not None

    def test_injection_is_not_repeated_by_the_next_pretool_call(self, transcript: str) -> None:
        _pending(transcript)
        par.handle(_post(transcript, json.dumps(PLAN)))
        assert pg.decide({"transcript_path": transcript})[0] == "already"

    def test_main_wording_settles_against_the_saved_request(
        self, transcript: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _pending(transcript)
        seen: dict[str, Any] = {}
        real = ps.settle_plan

        def spy(plan: dict[str, Any], record: dict[str, Any], **kw: Any) -> Any:
            seen.update(kw)
            return real(plan, record, **kw)

        monkeypatch.setattr(ps, "settle_plan", spy)
        par.handle(_post(transcript, json.dumps(PLAN), prompt="메인이 고쳐 쓴 요청"))
        assert _record(transcript)["status"] == "ok"
        assert seen["request"] == REQUEST and seen["context"] == CONTEXT

    def test_given_prompt_stands_in_when_the_request_file_is_gone(self, transcript: str) -> None:
        _pending(transcript)
        ps.prompt_path(transcript).unlink()
        par.handle(_post(transcript, json.dumps(PLAN), prompt=REQUEST))
        assert _record(transcript)["status"] == "ok"

    def test_placeholder_prompt_is_bad_input(self, transcript: str) -> None:
        _pending(transcript)
        out = par.handle(_post(transcript, json.dumps(PLAN), prompt="plan"))
        assert _record(transcript)["status"] == "bad_input"
        assert out is None or "additionalContext" not in out["hookSpecificOutput"]
        assert not ps.prompt_path(transcript).exists()

    def test_unparseable_output_ends_pending_and_the_gate_stops_denying(self, transcript: str) -> None:
        _pending(transcript)
        out = par.handle(_post(transcript, "계획을 못 만들겠다"))
        assert _record(transcript)["status"] == "bad_output"
        assert out is not None
        assert out["hookSpecificOutput"]["updatedToolOutput"]["content"][0]["text"] == par.FAILED_TEXT
        assert gate.check(_call(transcript, "Read")) is None

    def test_failure_event_records_error_agent(self, transcript: str) -> None:
        _pending(transcript)
        payload = {
            "hook_event_name": "PostToolUseFailure", "transcript_path": transcript, "tool_name": "Agent",
            "tool_input": PLANNER_INPUT, "error": "boom",
        }
        assert par.handle(payload) is None
        assert _record(transcript)["status"] == "error:agent"
        assert gate.check(_call(transcript, "Read")) is None
        assert not ps.prompt_path(transcript).exists()

    @pytest.mark.parametrize("change", [
        {"agent_id": "a1"}, {"tool_name": "Read"},
        {"tool_input": {"subagent_type": "lookup", "prompt": "x"}},
    ])
    def test_other_calls_leave_the_plan_alone(self, transcript: str, change: dict[str, Any]) -> None:
        _pending(transcript)
        assert par.handle({**_post(transcript, json.dumps(PLAN)), **change}) is None
        assert _record(transcript)["status"] == "pending"

    def test_off_without_the_env(self, transcript: str, monkeypatch: pytest.MonkeyPatch) -> None:
        _pending(transcript)
        monkeypatch.delenv("AGENT_DELEGATION")
        assert par.handle(_post(transcript, json.dumps(PLAN))) is None
        assert _record(transcript)["status"] == "pending"

    def test_a_settled_plan_is_not_overwritten(self, transcript: str) -> None:
        _pending(transcript)
        par.handle(_post(transcript, json.dumps(PLAN)))
        before = _record(transcript)
        assert par.handle(_post(transcript, "다른 결과")) is None
        assert _record(transcript) == before

    def test_never_raises_on_garbage(self) -> None:
        assert par.handle({"hook_event_name": "PostToolUse", "tool_response": 3}) is None
        assert par.handle({}) is None


class TestRegistration:
    def test_hooks_registered_only_in_agent_mode(self) -> None:
        assert plan_agent_hook_settings({}) == {}
        assert plan_agent_hook_settings({"AGENT_DELEGATION": "1"}) == {}
        assert plan_agent_hook_settings({"PLAN_GATE": "3"}) == {}
        hooks = plan_agent_hook_settings({"PLAN_GATE": "3", "AGENT_DELEGATION": "1"})["hooks"]
        assert set(hooks) == {"PostToolUse", "PostToolUseFailure"}
        for entries in hooks.values():
            matcher = re.compile(f"^(?:{entries[0]['matcher']})$")
            assert all(matcher.match(tool) for tool in pa.AGENT_TOOLS)
            assert "plan_agent_result.py" in entries[0]["hooks"][0]["command"]
        assert "plan_agent_result" not in json.dumps(guard_hook_settings())


class TestPlannerWaitingStep:
    WAITING = "2. 메일을 보낸다"

    def test_waiting_step_goes_after_the_request(self, transcript: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ps.STEPS_ENV, "1")
        monkeypatch.setattr(ps, "waiting_text", lambda _transcript: self.WAITING)
        _pending(transcript)
        result = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert result is not None and result.updated_input is not None
        prompt = result.updated_input["prompt"]
        assert prompt.startswith(REQUEST) and prompt.endswith(ps._steps_module().waiting_section(self.WAITING))
        assert result.updated_input["run_in_background"] is False

    def test_not_added_twice(self, transcript: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ps.STEPS_ENV, "1")
        monkeypatch.setattr(ps, "waiting_text", lambda _transcript: self.WAITING)
        _pending(transcript)
        already = {**PLANNER_INPUT, "prompt": REQUEST + "\n\n" + ps._steps_module().waiting_section(self.WAITING)}
        result = gate.check(_call(transcript, "Agent", already))
        assert result is not None and result.updated_input is not None
        assert result.updated_input["prompt"].count("[승인 대기 중인 단계]") == 1

    @pytest.mark.parametrize("steps", ["", "0"])
    def test_steps_off_leaves_the_prompt(self, transcript: str, monkeypatch: pytest.MonkeyPatch, steps: str) -> None:
        monkeypatch.setenv(ps.STEPS_ENV, steps)
        monkeypatch.setattr(ps, "waiting_text", lambda _transcript: self.WAITING)
        _pending(transcript)
        result = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert result is not None and result.updated_input is not None
        assert result.updated_input["prompt"] == REQUEST

    def test_nothing_waiting_leaves_the_prompt(self, transcript: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ps.STEPS_ENV, "1")
        monkeypatch.setattr(ps, "waiting_text", lambda _transcript: "")
        _pending(transcript)
        result = gate.check(_call(transcript, "Agent", dict(PLANNER_INPUT)))
        assert result is not None and result.updated_input is not None
        assert result.updated_input["prompt"] == REQUEST
