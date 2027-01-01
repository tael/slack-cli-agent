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


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _call(tool_id: str, name: str, at: float, **given: str) -> dict[str, object]:
    block = {"type": "tool_use", "id": tool_id, "name": name, "input": given}
    return {"type": "assistant", "timestamp": _stamp(at), "message": {"content": [block]}}


def _failed(tool_id: str, at: float, text: str) -> dict[str, object]:
    block = {"type": "tool_result", "tool_use_id": tool_id, "is_error": True, "content": text}
    return {"type": "user", "timestamp": _stamp(at), "message": {"content": [block]}}


def _transcript(path: Path, *rows: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _jsonl(path: Path, *rows: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _request(session: str, at: float, **extra: object) -> dict[str, object]:
    return {"kind": "request", "session_id": session, "at": at, "elapsed": 40.0, **extra}


def test_skill_script_run_without_opening_the_skill_is_a_signal(tmp_path: Path) -> None:
    script = "python3 /home/x/.bot/skills/installed/reader/scripts/read.py"
    _jsonl(tmp_path / "audit.jsonl", _request("s1", NOW - 100), _request("s2", NOW - 100))
    projects = tmp_path / "projects"
    _transcript(projects / "p" / "s1.jsonl", _call("t1", "Bash", NOW - 90, command=script),
                _call("t2", "Bash", NOW - 80, command=script))
    _transcript(projects / "p" / "s2.jsonl", _call("t3", "Skill", NOW - 90, skill="bot:reader"),
                _call("t4", "Bash", NOW - 80, command=script),
                _call("t5", "Bash", NOW - 70, command="grep -n x /home/x/.bot/skills/installed/other/scripts/a.py"),
                _call("t6", "Bash", NOW - 60, command="cat > note.md <<'END'\npython3 /b/skills/installed/x/a.py\nEND"))
    events, _ = tool.load_events(tmp_path, projects, NOW - DAY)
    assert [(e.cause, e.at) for e in events] == [("skill_unused/script_run", NOW - 90)]


def test_script_spelled_out_in_the_session_prompt_is_not_a_signal(tmp_path: Path) -> None:
    listed = "python3 /home/x/.bot/skills/installed/reader/scripts/read.py"
    other = "python3 /home/x/.bot/skills/installed/reader/scripts/other.py"
    _jsonl(tmp_path / "audit.jsonl", _request("s1", NOW - 100), _request("s2", NOW - 100))
    (tmp_path / "system-prompts").mkdir()
    (tmp_path / "system-prompts" / "s1.json").write_text(
        json.dumps({"system_prompt": "자주 쓰는 명령: python3 skills/installed/reader/scripts/read.py"}),
        encoding="utf-8")
    projects = tmp_path / "projects"
    _transcript(projects / "p" / "s1.jsonl", _call("t1", "Bash", NOW - 90, command=listed),
                _call("t2", "Bash", NOW - 80, command=other))
    _transcript(projects / "p" / "s2.jsonl", _call("t3", "Bash", NOW - 70, command=listed))
    events, _ = tool.load_events(tmp_path, projects, NOW - DAY)
    assert sorted(e.at for e in events) == [NOW - 80, NOW - 70]


def test_wasted_tool_calls_in_transcripts_are_ranked_by_kind(tmp_path: Path) -> None:
    _jsonl(tmp_path / "audit.jsonl", _request("s1", NOW - 100), _request("old", NOW - 40 * DAY))
    projects = tmp_path / "projects"
    _transcript(
        projects / "p" / "s1.jsonl",
        _failed("a", NOW - 90, "<tool_use_error>Error: No such tool available: WebSearch</tool_use_error>"),
        _failed("b", NOW - 80, "Exit code 143\nCommand timed out after 2m 30s\nsecret text"),
        _failed("c", NOW - 70, "Exit code 1\nlog: command not found"),
        _failed("d", NOW - 60, "PreToolUse:Bash hook error: File does not exist"),
    )
    _transcript(projects / "p" / "s1" / "subagents" / "agent-1.jsonl",
                _failed("e", NOW - 50, "Exit code 127\n(eval):1: command not found: nothing"))
    _transcript(projects / "p" / "old.jsonl", _failed("f", NOW - 40 * DAY, "Exit code 127"))
    events, _ = tool.load_events(tmp_path, projects, NOW - DAY)
    assert sorted((e.cause, e.cost) for e in events) == [
        ("tool_error/command_not_found", None), ("tool_error/timeout", 150.0), ("tool_error/unknown_tool", None)]
    body = tool.issue_body(tool.rank(events, 10.0, NOW)[0])
    assert "secret" not in body


def test_owner_corrections_are_labelled_once_and_ranked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    criteria = importlib.import_module("criteria-eval")
    state = tmp_path / ".bot"
    ask = {"channel": "C1", "thread_ts": "1", "user": "U0EXAMPLE1"}
    _jsonl(state / "audit.jsonl",
           _request("s1", NOW - 200, message_ts="1", question="해 줘", answer="했다", **ask),
           _request("s1", NOW - 100, message_ts="2", question="안 됐잖아", **ask),
           _request("s1", NOW - 40 * DAY, message_ts="0", question="예전 말", **ask))
    monkeypatch.setenv("CRITERIA_EVAL_OWNER", "U0EXAMPLE1")
    asked: list[str] = []

    def answer(prompt: str, schema: object, model: str) -> dict[str, object]:
        asked.append(prompt)
        return {"labels": [{"n": 1, "label": "교정 아님"}, {"n": 2, "label": "검증 없는 보고"}]}

    monkeypatch.setattr(criteria, "ask_claude", answer)
    assert tool.label_corrections(state, NOW - DAY) == 2
    assert tool.label_corrections(state, NOW - DAY) == 0
    assert len(asked) == 1 and "예전 말" not in asked[0]
    events, _ = tool.load_events(state)
    assert [(e.cause, e.at, e.cost) for e in events] == [("user_correction/unverified", NOW - 100, 40.0)]
    assert "안 됐잖아" not in (state / "criteria_eval" / "correction-labels.jsonl").read_text(encoding="utf-8")


def test_causes_not_adopted_are_input_to_the_next_round(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh({10: ("CLOSED", [])})
    monkeypatch.setattr(tool, "gh", gh)
    monkeypatch.setattr(tool.time, "time", lambda: NOW)
    tool.append_ledger(tmp_path, {**_filed(), "at": NOW - DAY * 3})
    tool.append_ledger(tmp_path, {"cause": "c_guard/z", "status": "rejected", "at": NOW - DAY, "pr": None,
                                  "note": "private note"})
    _jsonl(tmp_path / "pretool-guards.jsonl",
           {"time": NOW - 3600, "guard": "b_guard", "rule_id": "yy", "decision": "deny"})
    monkeypatch.setattr(tool, "label_corrections", lambda *a: 0)
    assert tool.main(["--state-dir", str(tmp_path), "--projects-dir", str(tmp_path / "none"), "--file-issue"]) == 0
    [(title, body)] = gh.created
    assert title == "개선 후보: b_guard/yy"
    assert "a_guard/x" in body and "#10" in body and "c_guard/z" in body
    assert "private note" not in body
    assert "등록: 개선 후보 순위" in body


def test_time_the_machine_slept_is_not_a_loss(tmp_path: Path) -> None:
    def turn(elapsed: float, asleep: float) -> dict[str, object]:
        parts = {"model_api_sec": elapsed - 30, "tool_sec": 20.0, "wall_minus_mono_sec": asleep}
        return _request("s", NOW - 60, elapsed=elapsed, time_breakdown=parts)

    _jsonl(tmp_path / "audit.jsonl", turn(1100.0, 1010.0), turn(1500.0, 1000.0), turn(400.0, 0.0))

    events, _ = tool.load_events(tmp_path)

    assert [event.cost for event in events if event.cause.startswith("slow_turn/")] == [200.0, 100.0]
