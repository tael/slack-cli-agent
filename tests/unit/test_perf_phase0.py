from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

from slack_cli_agent.engine.claude import _USAGE_KEY_MAP
from slack_cli_agent.engine.claude_interactive.completion import Completion
from slack_cli_agent.engine.claude_interactive.result_json import build_result
from slack_cli_agent.engine.claude_interactive.transcript_delta import compute_delta
from slack_cli_agent.engine.usage import Usage

_PATH = Path(__file__).resolve().parents[2] / "tools" / "perf_phase0.py"
_SPEC = importlib.util.spec_from_file_location("perf_phase0", _PATH)
assert _SPEC and _SPEC.loader
perf = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = perf
_SPEC.loader.exec_module(perf)


def _row(total: float) -> dict[str, Any]:
    return {
        "kind": "request", "ok": True, "channel": "D1", "question": perf.SLOS[0].sentence,
        "e2e_sec": {"total_sec": total},
        "stage_sec": {"retrieval": 0.1, "build_prompt": 0.1, "post": 0.2},
        "time_breakdown": {"transcript": True, "startup_sec": 0.2, "model_api_sec": 0.5},
    }


def test_bins_and_verdict_over_enough_samples() -> None:
    rows = [_row(1.5)] * perf.MIN_SAMPLES

    item = perf.measure(rows[0])

    assert round(item["Prompt/Boot"]) == 300
    assert round(item["미분류"]) == 400
    assert perf.judge(rows, perf.SLOS[0], perf.DM) == (perf.MIN_SAMPLES, 1.5, "합격")


def test_too_few_samples_is_not_a_pass() -> None:
    rows = [_row(1.0)] * (perf.MIN_SAMPLES - 1)

    assert perf.judge(rows, perf.SLOS[0], perf.DM)[2] == "판정 불가(표본 부족)"


def test_unrecorded_intervals_are_not_zero() -> None:
    row = _row(1.0)
    row["time_breakdown"] = {"transcript": False, "model_api_sec": 0.0}

    item = perf.measure(row)

    assert item["LLM"] is None
    assert item["Prompt/Boot"] is None
    assert item["thinking tok"] is None


def _audited_usage(path: Path, *usages: dict[str, Any]) -> dict[str, Any]:
    """The audit usage of a turn whose transcript holds each message twice, one row per content block."""
    rows = [
        {"type": "assistant", "message": {"id": f"m{index}", "usage": usage}}
        for index, usage in enumerate(usages) for _ in range(2)
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    result = build_result(
        Completion(
            reason="stop", prompt_id=None, last_assistant_message="답", session_id="s1",
            transcript_path=str(path), stop_hook_active=False, teammate_count=0, stop_count=1,
        ),
        compute_delta(path, 0),
        session_id="s1", duration_ms=1,
    )
    return Usage.from_native(result["usage"], _USAGE_KEY_MAP).as_audit_dict()


def test_transcript_thinking_tokens_reach_the_report(tmp_path: Path) -> None:
    usage = _audited_usage(
        tmp_path / "s1.jsonl",
        {"output_tokens": 50, "output_tokens_details": {"thinking_tokens": 30}},
        {"output_tokens": 20, "output_tokens_details": {"thinking_tokens": 5}},
    )

    assert perf.measure({**_row(1.0), "usage": usage})["thinking tok"] == 35


def test_turn_without_thinking_tokens_leaves_the_field_out(tmp_path: Path) -> None:
    usage = _audited_usage(tmp_path / "s1.jsonl", {"output_tokens": 50})

    assert "thinking_tokens" not in usage
    assert perf.measure({**_row(1.0), "usage": usage})["thinking tok"] is None
