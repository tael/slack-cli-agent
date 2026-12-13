from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from hook_support import run_hook

from slack_cli_agent.guard import finish_hook
from slack_cli_agent.guard.finish_checks import ToolCall, Turn, gave_up, plan_retried, stopped_unfinished
from slack_cli_agent.guard.pretool import plan_gate
from slack_cli_agent.guard.pretool.plan_gate import injected_path as plan_gate_injected_path

PLAN = {
    "status": "ok",
    "done_when": ["calendar listed", "weather listed"],
    "branches": [{"goal": "calendar"}, {"goal": "weather"}],
}

BLOCKED_ANSWER = (
    "- 캘린더: 확인 못 함. 시도한 경로 gws calendar (401 invalid_grant), Calendar.app (권한 없음(-1743))\n"
    "- 날씨: 서울 3도"
)


def _agent(kind: str) -> ToolCall:
    return ToolCall(name="Agent", input={"subagent_type": kind, "prompt": "x"})


def test_one_more_worker_call_than_branches_is_a_retry():
    calls = (_agent("handoff"), _agent("lookup"), _agent("handoff"))
    assert plan_retried(PLAN, calls)


def test_one_call_per_branch_is_not_a_retry():
    assert not plan_retried(PLAN, (_agent("handoff"), _agent("lookup")))


def test_planner_advisor_and_verifier_calls_do_not_count_as_retry():
    calls = (_agent("planner"), _agent("handoff"), _agent("lookup"), _agent("advisor"), _agent("verifier"))
    assert not plan_retried(PLAN, calls)


def test_plan_without_done_when_has_no_retry_step():
    calls = (_agent("handoff"), _agent("lookup"), _agent("handoff"))
    assert not plan_retried({**PLAN, "done_when": []}, calls)


def test_unfinished_plan_has_no_retry_step():
    calls = (_agent("handoff"), _agent("lookup"), _agent("handoff"))
    assert not plan_retried({**PLAN, "status": "pending"}, calls)
    assert not plan_retried(None, calls)


def test_retried_plan_turn_may_report_the_blocked_paths():
    turn = Turn(answer=BLOCKED_ANSWER, plan_retried=True)
    assert gave_up(turn) is None
    assert stopped_unfinished(turn) is None


def test_plan_turn_without_retry_still_flags():
    turn = Turn(answer=BLOCKED_ANSWER)
    assert gave_up(turn)
    assert stopped_unfinished(turn)


def _retried_transcript(tmp_path: Path) -> Path:
    rows = [{"type": "user", "uuid": "plan-turn", "message": {"role": "user", "content": "일정과 날씨 알려줘"}}]
    for n, kind in enumerate(("handoff", "lookup", "handoff")):
        rows.append({
            "type": "assistant",
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": f"t{n}", "name": "Agent", "input": {"subagent_type": kind, "prompt": "x"}},
            ]},
        })
    path = tmp_path / "plan.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    Path(str(path) + ".plan.json").write_text(json.dumps(PLAN, ensure_ascii=False), encoding="utf-8")
    return path


def _run(tmp_path: Path, transcript: Path) -> Any:
    env = {"FINISH_HOOK_STATE_DIR": str(tmp_path / "state"), "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000)}
    payload = {"session_id": "plan-retry", "transcript_path": str(transcript), "last_assistant_message": BLOCKED_ANSWER}
    result, proc = run_hook(finish_hook.HOOK_SCRIPT, payload, env)
    assert proc.returncode == 0
    return result


def test_hook_passes_blocked_report_after_plan_retry(tmp_path: Path) -> None:
    transcript = _retried_transcript(tmp_path)
    plan_gate_injected_path(str(transcript)).write_text("full", encoding="utf-8")
    assert _run(tmp_path, transcript) is None


def test_hook_blocks_same_report_when_no_plan_was_injected(tmp_path: Path) -> None:
    result = _run(tmp_path, _retried_transcript(tmp_path))
    assert result is not None and result["decision"] == "block"


def test_retry_brief_keeps_the_first_brief_prohibitions() -> None:
    text = plan_gate.render(PLAN, delegation=True)
    assert "금지 조건은 처음 지시문 것을 그대로 쓴다" in text


def test_expected_output_line_names_what_not_to_add() -> None:
    assert "후속 제안" in plan_gate.INJECT_OUTPUT
    assert "막힌 항목은 시도한 경로와 오류만" in plan_gate.INJECT_OUTPUT
