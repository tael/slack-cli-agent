from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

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
