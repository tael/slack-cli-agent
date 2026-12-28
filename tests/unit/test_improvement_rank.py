"""Checks the improvement ranking: order, owner-only causes, the ledger holds and the follow-up of fixes."""

from __future__ import annotations

import importlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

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


class FakeGh:
    """Stands in for the gh CLI: linked pull requests per issue, plus the issues it was asked to create."""

    def __init__(self, issues: dict[int, tuple[str, list[dict[str, object]]]] | None = None) -> None:
        self.issues = issues or {}
        self.created: list[tuple[str, str]] = []

    def __call__(self, *args: str) -> str:
        if args[0] == "api":
            number = int(next(a for a in args if a.startswith("number=")).split("=")[1])
            state, pulls = self.issues[number]
            nodes = [{"source": {"repository": {"nameWithOwner": tool.REPO}, **p}} for p in pulls]
            return json.dumps({"data": {"repository": {"issue": {
                "state": state, "timelineItems": {"nodes": nodes}}}}})
        if args[:2] == ("issue", "list"):
            return "[]"
        self.created.append((args[args.index("--title") + 1], args[args.index("--body") + 1]))
        return f"https://github.com/{tool.REPO}/issues/{900 + len(self.created)}\n"


def _pull(number: int, issue: int, merged_at: float | None, state: str = "MERGED") -> dict[str, object]:
    stamp = None if merged_at is None else datetime.fromtimestamp(merged_at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"number": number, "state": state, "mergedAt": stamp, "body": f"Refs #{issue}, #1156"}


def _filed(issue: int = 10, cause: str = "a_guard/x") -> dict[str, object]:
    return {"cause": cause, "status": "filed", "at": NOW - 3 * DAY, "issue": issue, "week": 9, "recent_loss": 90}


def _follow(tmp_path: Path, ledger: list[dict[str, object]], events: list[object], gh: FakeGh,
            now: float = NOW) -> list[dict[str, object]]:
    if not (tmp_path / tool.LEDGER).is_file():
        for row in ledger:
            tool.append_ledger(tmp_path, row)
    tool.follow_up(tmp_path, events, [], now, "P2", gh)
    return tool.read_ledger(tmp_path)


def test_closed_candidate_records_hypothesis_pull_request_and_verdict(tmp_path: Path) -> None:
    gh = FakeGh({10: ("CLOSED", [_pull(20, 10, NOW - 3600)])})
    row = _follow(tmp_path, [_filed()], [], gh)[-1]
    assert (row["status"], row["pr"], row["issue"], row["at"]) == ("merged", 20, 10, NOW - 3600)
    assert "a_guard/x" in str(row["hypothesis"])


def test_open_candidate_or_open_pull_request_records_nothing(tmp_path: Path) -> None:
    gh = FakeGh({10: ("OPEN", []), 11: ("CLOSED", [_pull(21, 11, None, "OPEN")])})
    assert len(_follow(tmp_path, [_filed(), _filed(11, "b_guard/y")], [], gh)) == 2


def test_candidate_closed_without_a_merged_pull_request_is_not_proposed_again(tmp_path: Path) -> None:
    mention = {"number": 30, "state": "MERGED", "mergedAt": "2027-01-01T00:00:00Z", "body": "first candidate #10"}
    ledger = _follow(tmp_path, [_filed()], [], FakeGh({10: ("CLOSED", [mention])}))
    assert ledger[-1]["status"] == "rejected"
    ranked = tool.rank(_events("a_guard/x", 3, 0.5), 10.0, NOW + 90 * DAY)
    assert tool.held("a_guard/x", ledger, NOW + 90 * DAY) == "rejected"
    assert tool.pick(ranked, ledger, NOW) is None


def test_worse_counts_after_a_fix_file_one_revert_issue(tmp_path: Path) -> None:
    merged = {"cause": "a_guard/x", "status": "merged", "at": NOW - 8 * DAY, "pr": 20}
    events = _events("a_guard/x", 2, 8.5) + _events("a_guard/x", 9, 7.5)
    gh = FakeGh()
    ledger = _follow(tmp_path, [merged], events, gh)
    measured = {r["window"]: (r["before"], r["after"], r["worsened"]) for r in ledger if r["status"] == "measured"}
    assert measured == {"24h": (2, 9, True), "7d": (2, 9, True)}
    assert [title for title, _ in gh.created] == ["개선 되돌리기: a_guard/x PR #20"]
    assert tool.held("a_guard/x", ledger, NOW + 30 * DAY) == "reverting"
    assert _follow(tmp_path, [], events, FakeGh({901: ("OPEN", [])})) == ledger


def test_better_counts_after_a_fix_are_recorded_without_a_revert(tmp_path: Path) -> None:
    merged = {"cause": "a_guard/x", "status": "merged", "at": NOW - 2 * DAY, "pr": 20}
    events = _events("a_guard/x", 9, 2.5) + _events("a_guard/x", 1, 1.5)
    gh = FakeGh()
    ledger = _follow(tmp_path, [merged], events, gh)
    assert [(r["window"], r["before"], r["after"], r["worsened"]) for r in ledger[1:]] == [("24h", 9, 1, False)]
    assert gh.created == []
    assert tool.held("a_guard/x", ledger, NOW) == "measuring"
    later = _follow(tmp_path, [], events, gh, NOW + 6 * DAY)
    assert [r["window"] for r in later[1:]] == ["24h", "7d"]


def test_more_traffic_alone_is_not_a_worsening() -> None:
    assert not tool.worsened(before=10, after=30, turns_before=100, turns_after=300)
    assert tool.worsened(before=10, after=30, turns_before=100, turns_after=100)


@pytest.mark.parametrize(("pulls", "verdict", "hold"), [
    ([_pull(22, 12, NOW)], "rejected", "rejected"),
    ([], "kept", ""),
])
def test_closed_revert_issue_settles_the_cause(
        tmp_path: Path, pulls: list[dict[str, object]], verdict: str, hold: str) -> None:
    ledger = [
        {"cause": "a_guard/x", "status": "merged", "at": NOW - 9 * DAY, "pr": 20},
        {"cause": "a_guard/x", "status": "revert_filed", "at": NOW - DAY, "pr": 20, "issue": 12},
    ]
    result = _follow(tmp_path, ledger, [], FakeGh({12: ("CLOSED", pulls)}))
    assert result[2]["status"] == verdict
    assert tool.held("a_guard/x", result, NOW) == hold
