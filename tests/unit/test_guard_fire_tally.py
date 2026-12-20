"""Checks the guard fire tally: window, per-decision counts, unobservable guards and the map check."""

from __future__ import annotations

import importlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

tally_tool = importlib.import_module("guard_fire_tally")

NOW = 1_800_000_000.0
DAY = 86400


def _write(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%S%z")


def _by_name(rows: list[Any]) -> dict[str, Any]:
    return {row.name: row for row in rows}


def _run(root: Path, days: float = 7) -> dict[str, Any]:
    return _by_name(tally_tool.tally([root], NOW - days * DAY, NOW))


def test_counts_pretool_decisions_inside_the_window_only(tmp_path: Path) -> None:
    _write(tmp_path / "pretool-guards.jsonl", [
        {"time": _iso(NOW - 3600), "guard": "scan_guard", "decision": "deny"},
        {"time": _iso(NOW - 7200), "guard": "scan_guard", "decision": "rewrite"},
        {"time": _iso(NOW - 8 * DAY), "guard": "scan_guard", "decision": "deny"},
        {"time": _iso(NOW - 60), "guard": "scan_guard", "decision": "error"},
    ])
    row = _run(tmp_path)["scan_guard"]
    assert dict(row.counts) == {"deny": 1, "rewrite": 1, "error": 1}
    assert row.fires == 2
    assert row.status == "fired"


def test_a_guard_with_a_log_but_no_rows_never_fired(tmp_path: Path) -> None:
    _write(tmp_path / "pretool-guards.jsonl", [{"time": _iso(NOW), "guard": "scan_guard", "decision": "deny"}])
    assert _run(tmp_path)["sleep_poll_guard"].status == "never fired"


def test_a_guard_without_a_log_is_unobservable_not_idle(tmp_path: Path) -> None:
    _write(tmp_path / "audit.jsonl", [{"kind": "rewrite_loss", "at": NOW - 5}])
    rows = _run(tmp_path)
    assert rows["BotMentionGuard"].status == "unobservable"
    assert rows["scan_guard"].status == "unobservable"
    assert rows["RewriteLossGuard"].status == "fired"


def test_an_unregistered_guard_name_in_the_log_gets_a_row(tmp_path: Path) -> None:
    _write(tmp_path / "pretool-guards.jsonl", [{"time": _iso(NOW), "guard": "retired_guard", "decision": "deny"}])
    assert _run(tmp_path)["retired_guard"].status == "not registered"


def test_naive_local_stop_log_time_and_sub_rows(tmp_path: Path) -> None:
    from slack_cli_agent.core.timezones import KST

    stamp = datetime.fromtimestamp(NOW - 60, KST).strftime("%Y-%m-%d %H:%M:%S")
    _write(tmp_path / "state" / "finish-hook-verify.jsonl", [
        {"t": stamp, "decision": "block", "finding": "advisor_skipped"},
        {"t": stamp, "decision": "allow", "logged": [{"name": "figurative", "detail": "x"}]},
    ])
    rows = _run(tmp_path)
    assert rows["finish_hook"].counts["deny"] == 1
    assert rows["finish_hook/advisor_skipped"].counts["deny"] == 1
    assert rows["finish_hook/figurative"].counts["context"] == 1


def test_torn_and_foreign_lines_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "pretool-guards.jsonl"
    good = json.dumps({"time": _iso(NOW), "guard": "scan_guard", "decision": "deny"})
    path.write_text(f"not json\n[1]\n\n{good}\n", encoding="utf-8")
    assert _run(tmp_path)["scan_guard"].fires == 1


def test_discover_roots_finds_dot_directories_with_a_log(tmp_path: Path) -> None:
    (tmp_path / ".bot").mkdir()
    (tmp_path / ".bot" / "audit.jsonl").write_text("", encoding="utf-8")
    (tmp_path / ".empty").mkdir()
    (tmp_path / "plain").mkdir()
    (tmp_path / "plain" / "audit.jsonl").write_text("", encoding="utf-8")
    assert tally_tool.discover_roots(tmp_path) == [tmp_path / ".bot"]


def test_render_lists_idle_and_unobservable_guards_separately(tmp_path: Path) -> None:
    _write(tmp_path / "pretool-guards.jsonl", [{"time": _iso(NOW), "guard": "scan_guard", "decision": "deny"}])
    text = tally_tool.render(tally_tool.tally([tmp_path], NOW - 7 * DAY, NOW), 7, 1)
    assert "never fired: " in text
    assert "unobservable: " in text
    assert "| scan_guard | pretool_log | 1 |" in text


def test_every_guard_module_is_in_the_map() -> None:
    assert tally_tool.map_problems() == []


def test_a_module_missing_from_the_map_is_reported(tmp_path: Path) -> None:
    (tmp_path / "newguard.py").write_text("", encoding="utf-8")
    problems = tally_tool.map_problems(tmp_path)
    assert any("guard/newguard.py: not in" in p for p in problems)
    assert any("does not exist" in p for p in problems)
