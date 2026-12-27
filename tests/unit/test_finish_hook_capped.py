"""A Stop block on a request at or near a cap must not ask for calls that will be refused."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard import finish_hook

pytestmark = pytest.mark.usefixtures("quality_rules_block")

ANSWER = "지금까지 로그 두 건을 봤다.\n원하시면 나머지도 이어서 확인해 볼게요"


def _block_reason(
    tmp_path: Path, *, calls: int = 0, main_tokens: int = 0, delegation: str = "0", age_sec: float = 0,
) -> str:
    asked_at = (datetime.now(UTC) - timedelta(seconds=age_sec)).isoformat()
    rows: list[dict[str, Any]] = [
        {"type": "user", "uuid": "turn-1", "timestamp": asked_at,
         "message": {"role": "user", "content": "로그 세 건을 모두 분석해줘"}},
    ]
    for index in range(calls):
        use_id = f"toolu_{index}"
        use = {"type": "tool_use", "id": use_id, "name": "Agent", "input": {"prompt": "조회"}}
        rows.append({"type": "assistant", "message": {"id": f"msg_{index}", "content": [use]}})
        rows.append({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": use_id, "content": "로그 1건"},
        ]}})
    rows.append({"type": "assistant", "message": {
        "id": "msg_answer", "usage": {"input_tokens": main_tokens}, "content": [{"type": "text", "text": ANSWER}],
    }})
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    env = {
        "FINISH_HOOK_STATE_DIR": str(tmp_path / "state"),
        "TURN_DEADLINE_MONO": str(time.monotonic() + 10_000),
        "AGENT_DELEGATION": delegation,
        "SCA_FINISH_VERIFY": "0",
    }
    payload = {"session_id": "fh-capped", "transcript_path": str(transcript), "last_assistant_message": ANSWER}
    result, _ = run_hook(finish_hook.HOOK_SCRIPT, payload, env)
    assert result is not None and result["decision"] == "block"
    return str(result["reason"])


class TestCappedBlock:
    def test_block_under_the_cap_says_nothing_about_it(self, tmp_path: Path) -> None:
        assert "작업자를 부르지 않는다" not in _block_reason(tmp_path, calls=1)

    def test_worker_call_cap_forbids_workers_and_keeps_direct_lookup(self, tmp_path: Path) -> None:
        reason = _block_reason(tmp_path, calls=8)
        assert "작업자를 부르지 않는다" in reason
        assert "미확인" in reason
        assert "메인의 직접 도구 호출도" not in reason

    def test_main_token_cap_on_a_delegating_turn_forbids_direct_lookup_too(self, tmp_path: Path) -> None:
        reason = _block_reason(tmp_path, main_tokens=500_000, delegation="1")
        assert "작업자를 부르지 않는다" in reason
        assert "메인의 직접 도구 호출도" in reason

    def test_a_block_just_before_the_time_cap_says_how_much_is_left(self, tmp_path: Path) -> None:
        reason = _block_reason(tmp_path, age_sec=270)
        assert "경과 시간 상한 300초까지" in reason
        assert "미확인" in reason
        assert "메인의 직접 도구 호출도" not in reason

    def test_a_delegating_turn_near_the_time_cap_is_told_direct_calls_are_refused_too(self, tmp_path: Path) -> None:
        reason = _block_reason(tmp_path, age_sec=270, delegation="1")
        assert "경과 시간 상한 300초까지" in reason
        assert "메인의 직접 도구 호출도" in reason

    def test_a_block_well_before_the_time_cap_says_nothing_about_it(self, tmp_path: Path) -> None:
        assert "경과 시간 상한" not in _block_reason(tmp_path, age_sec=100)
