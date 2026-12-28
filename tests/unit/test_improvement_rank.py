"""Checks the improvement ranking: order, owner-only causes, the ledger holds and the before/after counts."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

tool = importlib.import_module("improvement_rank")

NOW = 1_800_000_000.0
DAY = 86400


def _events(cause: str, count: int, days_ago: float) -> list[object]:
    return [tool.Event(cause, NOW - days_ago * DAY, None) for _ in range(count)]


def test_recent_loss_outranks_a_larger_cause_that_stopped() -> None:
    events = _events("agent_cap/agent_cap", 90, 5) + _events("scan_guard/wide", 3, 0.5)
    ranked = tool.rank(events, 10.0, NOW)
    assert [c.cause for c in ranked] == ["scan_guard/wide", "agent_cap/agent_cap"]
    assert (ranked[0].recent_loss, ranked[1].recent_loss, ranked[1].week_loss) == (30.0, 0, 900.0)


def test_security_cause_is_never_picked() -> None:
    events = _events("credential_read_guard/dir", 9, 0.5) + _events("scan_guard/wide", 1, 0.5)
    ranked = tool.rank(events, 10.0, NOW)
    assert ranked[0].route == tool.OWNER
    assert tool.pick(ranked, [], NOW).cause == "scan_guard/wide"


def test_rejected_and_measured_causes_are_not_proposed_again() -> None:
    ranked = tool.rank(_events("a_guard/x", 3, 0.5) + _events("b_guard/y", 2, 0.5), 10.0, NOW)
    ledger = [
        {"cause": "a_guard/x", "status": "rejected", "at": NOW - 90 * DAY},
        {"cause": "b_guard/y", "status": "merged", "at": NOW - DAY},
    ]
    assert tool.pick(ranked, ledger, NOW) is None
    ledger[1]["at"] = NOW - 8 * DAY
    assert tool.pick(ranked, ledger, NOW).cause == "b_guard/y"


def test_effect_waits_for_the_full_window() -> None:
    merged = NOW - 2 * DAY
    events = _events("a_guard/x", 4, 2.5) + _events("a_guard/x", 1, 1.5)
    assert tool.effect("a_guard/x", merged, events, NOW) == {"24h": {"before": 4, "after": 1}, "7d": None}


def test_log_text_does_not_reach_the_issue(tmp_path: Path) -> None:
    row = {"time": NOW, "guard": "scan_guard", "rule_id": "read /private/path", "decision": "deny",
           "input_summary": "secret text"}
    (tmp_path / "pretool-guards.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    events, trip = tool.load_events(tmp_path)
    body = tool.issue_body(tool.rank(events, trip, NOW)[0])
    assert "scan_guard/other" in body
    assert "private" not in body and "secret text" not in body
