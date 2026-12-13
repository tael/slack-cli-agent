from __future__ import annotations

import io
import json
import time
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.guard.plan_agent import PLANNER_NAME
from slack_cli_agent.guard.pretool import delegation_guard as dg
from slack_cli_agent.guard.pretool import plan_gate as pg
from slack_cli_agent.guard.pretool.serial_read_guard import responses_since_prompt

SNOW = "mcp__snowflake__run_snowflake_query"
JIRA = "mcp__jira__jira_search"


def _plan(delegates: tuple[str, ...] = ("analyst", "lookup", "slack"), status: str = "ok") -> dict[str, Any]:
    return {
        "status": status, "type": "branch", "finished_at": time.time(),
        "branches": [
            {"goal": f"갈래{i}", "source": f"원천{i}", "depends_on": [], "delegate": d, "returns": "건수"}
            for i, d in enumerate(delegates, start=1)
        ],
    }


class _Log:

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = [
            {"type": "user", "message": {"role": "user", "content": "세 원천 건수를 알려줘"}},
        ]
        self._n = 0

    def call(self, *names: str, denied: str = "", subagent: str = "") -> list[str]:
        self._n += 1
        ids = [f"t{self._n}_{i}" for i in range(len(names))]
        pairs = list(zip(ids, names, strict=True))
        self.records.append({"type": "assistant", "message": {"id": f"m{self._n}", "content": [
            {"type": "tool_use", "id": tid, "name": name,
             "input": {"subagent_type": subagent} if subagent else {"q": tid}} for tid, name in pairs
        ]}})
        self.records.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": tid,
             "content": f"PreToolUse:{name} hook error: {denied} 거부" if denied else "결과"}
            for tid, name in pairs
        ]}})
        return ids

    def judge(self, name: str, plan: dict[str, Any] | None) -> str:
        return dg.judge(responses_since_prompt(self.records, dg.MARKER), "new", name, {}, plan)


class TestVerdict:
    def test_rejects_external_direct_lookup_before_worker_call(self) -> None:
        assert _Log().judge(SNOW, _plan()) == "deny_first"

    def test_local_reads_and_bash_are_not_inspected(self) -> None:
        log = _Log()
        assert log.judge("Read", _plan()) == "not_lookup"
        assert log.judge("Bash", _plan()) == "not_lookup"
        assert log.judge("ToolSearch", _plan()) == "not_lookup"

    def test_plan_without_delegation_branch_passes(self) -> None:
        assert _Log().judge(SNOW, _plan(("none", "none"))) == "no_plan"
        assert _Log().judge(SNOW, None) == "no_plan"
        assert _Log().judge(SNOW, _plan(status="pending")) == "no_plan"
        assert _Log().judge(SNOW, {**_plan(), "type": "short"}) == "no_plan"

    def test_allows_up_to_two_sample_checks_after_calling_worker(self) -> None:
        log = _Log()
        log.call("Agent", "Agent", "Agent")
        assert log.judge(JIRA, _plan()) == "verify"
        log.call(JIRA)
        assert log.judge(JIRA, _plan()) == "verify"
        log.call(SNOW)
        assert log.judge(JIRA, _plan()) == "deny_budget"

    def test_planner_call_is_not_the_first_worker_call(self) -> None:
        log = _Log()
        log.call("Agent", subagent=PLANNER_NAME)
        assert log.judge(SNOW, _plan()) == "deny_first"
        log.call("Agent", subagent="lookup")
        assert log.judge(SNOW, _plan()) == "verify"

    def test_direct_lookup_before_worker_call_is_not_put_in_budget(self) -> None:
        log = _Log()
        log.call(SNOW, denied=dg.MARKER)
        log.call("Agent")
        assert log.judge(SNOW, _plan()) == "verify"

    def test_does_not_block_when_rejections_pile_up_twice(self) -> None:
        log = _Log()
        log.call(SNOW, denied=dg.MARKER)
        log.call(JIRA, denied=dg.MARKER)
        assert log.judge(SNOW, _plan()) == "exhausted"

    def test_rejects_all_direct_lookups_bundled_in_one_response(self) -> None:
        log = _Log()
        log.records.append({"type": "assistant", "message": {"id": "mx", "content": [
            {"type": "tool_use", "id": f"s{i}", "name": SNOW, "input": {"i": i}} for i in range(3)
        ]}})
        log.records.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"s{i}", "content": f"{dg.MARKER} 거부"} for i in range(2)
        ]}})
        responses = responses_since_prompt(log.records, dg.MARKER)
        assert dg.judge(responses, "s2", SNOW, {}, _plan()) == "deny_first"

    def test_hook_feedback_line_is_not_seen_as_a_new_request(self) -> None:
        log = _Log()
        log.call("Agent")
        log.call(JIRA)
        log.call(JIRA)
        feedback = {"role": "user", "content": "Stop hook feedback:\n근거 없음"}
        log.records.append({"type": "user", "isMeta": True, "message": feedback})
        records = dg.request_records(log.records)
        assert dg.judge(responses_since_prompt(records, dg.MARKER), "new", SNOW, {}, _plan()) == "deny_budget"

    def test_earlier_agent_in_same_response_counts_too(self) -> None:
        log = _Log()
        log.records.append({"type": "assistant", "message": {"id": "mx", "content": [
            {"type": "tool_use", "id": "a1", "name": "Agent", "input": {}},
            {"type": "tool_use", "id": "new", "name": SNOW, "input": {}},
        ]}})
        assert dg.judge(responses_since_prompt(log.records, dg.MARKER), "new", SNOW, {}, _plan()) == "verify"

    def test_does_not_count_previous_request_calls_if_new_request(self) -> None:
        log = _Log()
        log.call("Agent")
        log.call(JIRA)
        log.call(JIRA)
        log.records.append({"type": "user", "message": {"role": "user", "content": "다음 질문"}})
        assert log.judge(SNOW, _plan()) == "deny_first"


class TestPhrasing:
    def test_first_rejection_names_the_agent_call_to_delegate(self) -> None:
        reason = dg.build_reason("deny_first", _plan(("analyst", "slack")))
        assert reason.startswith(dg.MARKER)
        assert 'Agent(subagent_type="analyst"' in reason and 'Agent(subagent_type="slack"' in reason

    def test_writes_first_delegation_branch_when_only_dependent_branches(self) -> None:
        plan = _plan(("analyst",))
        plan["branches"][0]["depends_on"] = [2]
        assert 'Agent(subagent_type="analyst"' in dg.build_reason("deny_first", plan)

    def test_budget_rejection_says_to_delegate_again(self) -> None:
        reason = dg.build_reason("deny_budget", _plan(), budget=2)
        assert reason.startswith(dg.MARKER) and "2번" in reason and "다시 맡긴다" in reason


def _run(monkeypatch: Any, capsys: Any, data: dict[str, Any]) -> str:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(data)))
    assert dg.main([]) == 0
    return capsys.readouterr().out


class TestHook:
    @pytest.fixture
    def transcript(self, tmp_path: Path) -> Path:
        path = tmp_path / "s.jsonl"
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in _Log().records) + "\n")
        pg.plan_path(str(path)).write_text(json.dumps(_plan()))
        return path

    def _data(self, transcript: Path, **extra: Any) -> dict[str, Any]:
        return {"transcript_path": str(transcript), "tool_name": SNOW, "tool_input": {}, "tool_use_id": "x", **extra}

    def test_delegation_turn_emits_rejection(self, monkeypatch: Any, capsys: Any, transcript: Path) -> None:
        monkeypatch.setenv(pg.PLAN_GATE_ENV, "3")
        monkeypatch.setenv(pg.AGENT_DELEGATION_ENV, "1")
        out = json.loads(_run(monkeypatch, capsys, self._data(transcript)))["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny"
        assert out["permissionDecisionReason"].startswith(dg.MARKER)

    @pytest.mark.parametrize(("gate", "delegation"), [("", "1"), ("3", ""), ("0", "1")])
    def test_quiet_when_plan_or_delegation_is_off(
        self, monkeypatch: Any, capsys: Any, transcript: Path, gate: str, delegation: str,
    ) -> None:
        monkeypatch.setenv(pg.PLAN_GATE_ENV, gate)
        monkeypatch.setenv(pg.AGENT_DELEGATION_ENV, delegation)
        assert _run(monkeypatch, capsys, self._data(transcript)) == ""

    def test_does_not_see_calls_of_worker_itself(self, monkeypatch: Any, capsys: Any, transcript: Path) -> None:
        monkeypatch.setenv(pg.PLAN_GATE_ENV, "3")
        monkeypatch.setenv(pg.AGENT_DELEGATION_ENV, "1")
        assert _run(monkeypatch, capsys, self._data(transcript, agent_id="w1")) == ""

    def test_a_plan_on_standby_waits_until_it_is_decided(self, monkeypatch: Any, transcript: Path) -> None:
        monkeypatch.setenv(pg.PLAN_GATE_ENV, "3")
        monkeypatch.setenv(pg.AGENT_DELEGATION_ENV, "1")
        path = pg.plan_path(str(transcript))
        path.write_text(json.dumps({**_plan(), "status": "pending", "started_at": time.time()}))
        clock = [time.time()]

        def sleep(sec: float) -> None:
            clock[0] += sec
            path.write_text(json.dumps(_plan()))

        verdict, _ = dg.decide(self._data(transcript), sleep=sleep, clock=lambda: clock[0])
        assert verdict == "deny_first"

    def test_engine_guard_is_in_dispatcher(self) -> None:
        from slack_cli_agent.guard.pretool import dispatch

        assert (dg.NAME, dg.__name__, False) in dispatch.ORDER
