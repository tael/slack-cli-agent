"""위임 턴에서 계획이 작업자에게 맡긴 조회를 메인이 직접 하지 못하게 막는다.

계획은 갈래마다 작업자를 정했는데 메인이 계획 도착 전에 고른 도구로 바로 조회하거나,
작업자 결과가 모자라면 그 갈래를 넘겨받아 직접 조회를 길게 이어 갔다.
"""

from __future__ import annotations

import io
import json
import time
from pathlib import Path
from typing import Any

import pytest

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
    """요청 하나의 세션 기록을 만든다."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = [
            {"type": "user", "message": {"role": "user", "content": "세 원천 건수를 알려줘"}},
        ]
        self._n = 0

    def call(self, *names: str, denied: str = "") -> list[str]:
        """한 응답에 도구를 부르고 결과를 붙인다. denied 면 그 표지로 거부된 결과다."""
        self._n += 1
        ids = [f"t{self._n}_{i}" for i in range(len(names))]
        pairs = list(zip(ids, names, strict=True))
        self.records.append({"type": "assistant", "message": {"id": f"m{self._n}", "content": [
            {"type": "tool_use", "id": tid, "name": name, "input": {"q": tid}} for tid, name in pairs
        ]}})
        self.records.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": tid,
             "content": f"PreToolUse:{name} hook error: {denied} 거부" if denied else "결과"}
            for tid, name in pairs
        ]}})
        return ids

    def judge(self, name: str, plan: dict[str, Any] | None) -> str:
        return dg.judge(responses_since_prompt(self.records, dg.MARKER), "new", name, {}, plan)


class Test판정:
    def test_작업자_호출_전_외부_직접조회는_거부한다(self) -> None:
        assert _Log().judge(SNOW, _plan()) == "deny_first"

    def test_로컬_읽기와_Bash_는_보지_않는다(self) -> None:
        log = _Log()
        assert log.judge("Read", _plan()) == "not_lookup"
        assert log.judge("Bash", _plan()) == "not_lookup"
        assert log.judge("ToolSearch", _plan()) == "not_lookup"

    def test_위임_갈래가_없는_계획은_통과한다(self) -> None:
        assert _Log().judge(SNOW, _plan(("none", "none"))) == "no_plan"
        assert _Log().judge(SNOW, None) == "no_plan"
        assert _Log().judge(SNOW, _plan(status="pending")) == "no_plan"
        assert _Log().judge(SNOW, {**_plan(), "type": "short"}) == "no_plan"

    def test_작업자를_부른_뒤엔_표본확인_두번까지_허용한다(self) -> None:
        log = _Log()
        log.call("Agent", "Agent", "Agent")
        assert log.judge(JIRA, _plan()) == "verify"
        log.call(JIRA)
        assert log.judge(JIRA, _plan()) == "verify"
        log.call(SNOW)
        assert log.judge(JIRA, _plan()) == "deny_budget"

    def test_작업자_호출_전_직접조회는_예산에_넣지_않는다(self) -> None:
        log = _Log()
        log.call(SNOW, denied=dg.MARKER)
        log.call("Agent")
        assert log.judge(SNOW, _plan()) == "verify"

    def test_거부가_두번_쌓이면_막지_않는다(self) -> None:
        log = _Log()
        log.call(SNOW, denied=dg.MARKER)
        log.call(JIRA, denied=dg.MARKER)
        assert log.judge(SNOW, _plan()) == "exhausted"

    def test_한_응답에_묶은_직접조회는_모두_거부한다(self) -> None:
        log = _Log()
        log.records.append({"type": "assistant", "message": {"id": "mx", "content": [
            {"type": "tool_use", "id": f"s{i}", "name": SNOW, "input": {"i": i}} for i in range(3)
        ]}})
        log.records.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"s{i}", "content": f"{dg.MARKER} 거부"} for i in range(2)
        ]}})
        responses = responses_since_prompt(log.records, dg.MARKER)
        assert dg.judge(responses, "s2", SNOW, {}, _plan()) == "deny_first"

    def test_훅_피드백_줄은_새_요청으로_보지_않는다(self) -> None:
        log = _Log()
        log.call("Agent")
        log.call(JIRA)
        log.call(JIRA)
        feedback = {"role": "user", "content": "Stop hook feedback:\n근거 없음"}
        log.records.append({"type": "user", "isMeta": True, "message": feedback})
        records = dg.request_records(log.records)
        assert dg.judge(responses_since_prompt(records, dg.MARKER), "new", SNOW, {}, _plan()) == "deny_budget"

    def test_같은_응답의_앞선_Agent_도_센다(self) -> None:
        log = _Log()
        log.records.append({"type": "assistant", "message": {"id": "mx", "content": [
            {"type": "tool_use", "id": "a1", "name": "Agent", "input": {}},
            {"type": "tool_use", "id": "new", "name": SNOW, "input": {}},
        ]}})
        assert dg.judge(responses_since_prompt(log.records, dg.MARKER), "new", SNOW, {}, _plan()) == "verify"

    def test_새_요청이면_앞_요청_호출을_세지_않는다(self) -> None:
        log = _Log()
        log.call("Agent")
        log.call(JIRA)
        log.call(JIRA)
        log.records.append({"type": "user", "message": {"role": "user", "content": "다음 질문"}})
        assert log.judge(SNOW, _plan()) == "deny_first"


class Test문구:
    def test_첫_거부는_맡길_Agent_호출을_적는다(self) -> None:
        reason = dg.build_reason("deny_first", _plan(("analyst", "slack")))
        assert reason.startswith(dg.MARKER)
        assert 'Agent(subagent_type="analyst"' in reason and 'Agent(subagent_type="slack"' in reason

    def test_의존_갈래뿐이면_첫_위임_갈래를_적는다(self) -> None:
        plan = _plan(("analyst",))
        plan["branches"][0]["depends_on"] = [2]
        assert 'Agent(subagent_type="analyst"' in dg.build_reason("deny_first", plan)

    def test_예산_거부는_다시_맡기라고_한다(self) -> None:
        reason = dg.build_reason("deny_budget", _plan(), budget=2)
        assert reason.startswith(dg.MARKER) and "2번" in reason and "다시 맡긴다" in reason


def _run(monkeypatch: Any, capsys: Any, data: dict[str, Any]) -> str:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(data)))
    assert dg.main([]) == 0
    return capsys.readouterr().out


class Test훅:
    @pytest.fixture
    def transcript(self, tmp_path: Path) -> Path:
        path = tmp_path / "s.jsonl"
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in _Log().records) + "\n")
        pg.plan_path(str(path)).write_text(json.dumps(_plan()))
        return path

    def _data(self, transcript: Path, **extra: Any) -> dict[str, Any]:
        return {"transcript_path": str(transcript), "tool_name": SNOW, "tool_input": {}, "tool_use_id": "x", **extra}

    def test_위임_턴이면_거부를_낸다(self, monkeypatch: Any, capsys: Any, transcript: Path) -> None:
        monkeypatch.setenv(pg.PLAN_GATE_ENV, "3")
        monkeypatch.setenv(pg.AGENT_DELEGATION_ENV, "1")
        out = json.loads(_run(monkeypatch, capsys, self._data(transcript)))["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny"
        assert out["permissionDecisionReason"].startswith(dg.MARKER)

    @pytest.mark.parametrize(("gate", "delegation"), [("", "1"), ("3", ""), ("0", "1")])
    def test_계획_또는_위임이_꺼지면_조용하다(
        self, monkeypatch: Any, capsys: Any, transcript: Path, gate: str, delegation: str,
    ) -> None:
        monkeypatch.setenv(pg.PLAN_GATE_ENV, gate)
        monkeypatch.setenv(pg.AGENT_DELEGATION_ENV, delegation)
        assert _run(monkeypatch, capsys, self._data(transcript)) == ""

    def test_작업자_자신의_호출은_보지_않는다(self, monkeypatch: Any, capsys: Any, transcript: Path) -> None:
        monkeypatch.setenv(pg.PLAN_GATE_ENV, "3")
        monkeypatch.setenv(pg.AGENT_DELEGATION_ENV, "1")
        assert _run(monkeypatch, capsys, self._data(transcript, agent_id="w1")) == ""

    def test_대기중_계획은_정해질_때까지_기다린다(self, monkeypatch: Any, transcript: Path) -> None:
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

    def test_엔진_훅_목록에_들어_있다(self) -> None:
        from slack_cli_agent.engine.claude import guard_hook_settings

        commands = [
            h["command"] for group in guard_hook_settings()["hooks"]["PreToolUse"] for h in group["hooks"]
        ]
        assert any(str(dg.HOOK_SCRIPT) in c for c in commands)
