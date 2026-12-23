from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard import finish_hook
from slack_cli_agent.guard import finish_review as fr
from slack_cli_agent.guard.pretool import plan_gate
from slack_cli_agent.guard.pretool.plan_gate import injected_path as plan_gate_injected_path

pytestmark = pytest.mark.usefixtures("quality_rules_block")

PLAN = {
    "status": "ok",
    "type": "branch",
    "done_when": ["calendar listed"],
    "branches": [{"goal": "calendar"}],
    "inputs": [],
    "output": {"form": "목록", "items": ["오늘 캘린더 일정", "서울 현재 날씨"]},
}

BLOCKED_ANSWER = "- 캘린더: 확인 못 함 (gws 401)\n- 날씨: 서울 3도"


def test_injected_output_line_keeps_unblock_conditions_and_warnings() -> None:
    line = plan_gate.INJECT_OUTPUT
    for kept in ("풀리는 조건", "기한", "경고", "출처"):
        assert kept in line
    assert "시도한 경로와 오류만" not in line


def test_injected_output_line_drops_constraint_confirmations_and_process_reports() -> None:
    line = plan_gate.INJECT_OUTPUT
    for dropped in ("요청 제약을 지켰다는 확인", "작업 과정", "교차 확인"):
        assert dropped in line


def test_judge_does_not_count_kept_kinds_as_extra() -> None:
    assert plan_gate.OUTPUT_KEEP in fr._OUTPUT_CHECK_PROMPT
    assert plan_gate.OUTPUT_DROP in fr._OUTPUT_CHECK_PROMPT


def _transcript(tmp_path: Path) -> Path:
    row = {"type": "user", "uuid": "plan-turn", "message": {"role": "user", "content": "일정과 날씨 알려줘"}}
    path = tmp_path / "plan.jsonl"
    path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    Path(str(path) + ".plan.json").write_text(json.dumps(PLAN, ensure_ascii=False), encoding="utf-8")
    return path


def _run(tmp_path: Path, transcript: Path) -> Any:
    env = {"FINISH_HOOK_STATE_DIR": str(tmp_path / "state"), "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000)}
    payload = {"session_id": "plan-out", "transcript_path": str(transcript), "last_assistant_message": BLOCKED_ANSWER}
    result, proc = run_hook(finish_hook.HOOK_SCRIPT, payload, env)
    assert proc.returncode == 0
    return result


def test_block_on_planned_turn_repeats_the_expected_output(tmp_path: Path) -> None:
    transcript = _transcript(tmp_path)
    plan_gate_injected_path(str(transcript)).write_text("full", encoding="utf-8")
    result = _run(tmp_path, transcript)
    assert result is not None and result["decision"] == "block"
    assert "오늘 캘린더 일정, 서울 현재 날씨" in result["reason"]
    assert plan_gate.OUTPUT_DROP in result["reason"]


def test_block_without_injected_plan_has_no_output_reminder(tmp_path: Path) -> None:
    result = _run(tmp_path, _transcript(tmp_path))
    assert result is not None and result["decision"] == "block"
    assert "오늘 캘린더 일정, 서울 현재 날씨" not in result["reason"]
