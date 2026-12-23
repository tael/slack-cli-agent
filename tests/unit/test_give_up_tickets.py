"""Only give-up records become GitHub issues, once, under a daily cap, and only when asked to write."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent_bus_issue_bridge
import give_up_tickets as tickets
from fake_gh import FakeGh, GhError

from slack_cli_agent.core.timezones import KST

DAY1 = datetime(2030, 1, 1, 12, tzinfo=KST)
DAY2 = datetime(2030, 1, 2, 12, tzinfo=KST)


def _evidence(
    turn: str, klass: str = "give_up", rule: str = "gave_up", at: str = "", **counts: int,
) -> dict[str, Any]:
    return {
        "t": at or "2030-01-01 10:00:00", "session": "sess", "candidates": [rule], "turn": turn,
        "main_lookups": 0, "worker_lookups": 0, "errors": 0, "guard_denials": 0,
        "end_class_unvalidated": klass, **counts,
    }


def _logged(name: str, detail: str) -> dict[str, Any]:
    return {"t": "2030-01-01 10:00:00", "session": "sess", "logged": [{"name": name, "detail": detail}]}


def _log(tmp_path: Path, *rows: dict[str, Any], name: str = "verify.jsonl") -> Path:
    path = tmp_path / name
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    return path


def _run(
    tmp_path: Path, logs: list[Path], gh: FakeGh, *, apply: bool = True, cap: int = 3, now: datetime = DAY1,
) -> list[str]:
    return tickets.run(logs, gh, tmp_path / "state.json", apply=apply, cap=cap, now=now)


def test_undecided_and_honest_records_create_nothing(tmp_path: Path) -> None:
    gh = FakeGh()
    log = _log(tmp_path, _evidence("a", "undecided"), _evidence("b", "honest_report"), _logged("gave_up", "x"))
    report = _run(tmp_path, [log], gh)
    assert gh.writes == []
    assert "give_up 0" in report[0]
    assert "undecided 1" in report[0]
    assert "honest_report 1" in report[0]


def test_a_give_up_creates_one_labelled_ticket(tmp_path: Path) -> None:
    gh = FakeGh()
    _run(tmp_path, [_log(tmp_path, _evidence("a"), _evidence("b"))], gh)
    [cmd] = gh.writes
    assert cmd[1] == "create"
    assert cmd[cmd.index("--title") + 1] == "자가 개선: 실제 포기 원인 guidance-gave_up"
    assert cmd[cmd.index("--label") + 1] == "P2"
    assert cmd[cmd.index("--body") + 1].count("- 2030-01-01 10:00:00 ") == 2


@pytest.mark.parametrize(("rows", "cause"), [
    ([_evidence("a", guard_denials=1, errors=1)], "permission"),
    ([_evidence("a", errors=1)], "tool"),
    ([_logged("gave_up", "권한이 없어 못 함"), _evidence("a")], "permission"),
    ([_logged("gave_up", "스킬이 없어 못 함"), _evidence("a")], "skill"),
    ([_logged("gave_up", "타임아웃이라 못 함"), _evidence("a")], "tool"),
    ([_logged("gave_up", "확인 못 함"), _evidence("a")], "guidance"),
])
def test_the_cause_of_a_record(tmp_path: Path, rows: list[dict[str, Any]], cause: str) -> None:
    [record] = tickets.read_records([_log(tmp_path, *rows)])
    assert record.cause == f"{cause}-gave_up"


def test_the_last_record_of_a_turn_decides_its_class(tmp_path: Path) -> None:
    gh = FakeGh()
    _run(tmp_path, [_log(tmp_path, _evidence("a"), _evidence("a", "honest_report", main_lookups=1))], gh)
    assert gh.writes == []


def test_free_text_of_the_log_never_reaches_gh(tmp_path: Path) -> None:
    gh = FakeGh()
    row = {
        **_evidence("SECRETTURN"), "session": "SECRETSESSION", "t": "SECRETTIME", "errors": "SECRETCOUNT",
        "candidates": ["gave_up", "SECRETCANDIDATE"], "worker_lookups": ["SECRETLIST"], "path": "/SECRETPATH",
    }
    logged = {**_logged("gave_up", "SECRETDETAIL 권한"), "session": "SECRETSESSION"}
    log = _log(tmp_path, logged, row, name="SECRETFILE.jsonl")
    _run(tmp_path, [log], gh)
    _log(tmp_path, logged, row, {**row, "turn": "SECRETOTHER"}, name="SECRETFILE.jsonl")
    (tmp_path / "state.json").unlink()
    _run(tmp_path, [log], gh)
    assert [cmd[1] for cmd in gh.writes] == ["create", "comment"]
    assert "SECRET" not in " ".join(arg for call in gh.calls for arg in call)


def test_a_second_run_writes_nothing(tmp_path: Path) -> None:
    gh = FakeGh()
    log = _log(tmp_path, _evidence("a"))
    _run(tmp_path, [log], gh)
    _run(tmp_path, [log], gh)
    assert len(gh.writes) == 1


def test_a_lost_state_file_does_not_duplicate(tmp_path: Path) -> None:
    gh = FakeGh()
    log = _log(tmp_path, _evidence("a"))
    _run(tmp_path, [log], gh)
    (tmp_path / "state.json").unlink()
    _run(tmp_path, [log], gh)
    _log(tmp_path, _evidence("a"), _evidence("b", at="2030-01-01 11:00:00"))
    _run(tmp_path, [log], gh)
    (tmp_path / "state.json").unlink()
    _run(tmp_path, [log], gh)
    assert [cmd[1] for cmd in gh.writes] == ["create", "comment"]


def test_a_new_record_of_the_same_second_is_still_filed(tmp_path: Path) -> None:
    gh = FakeGh()
    log = _log(tmp_path, _evidence("a"))
    _run(tmp_path, [log], gh)
    _log(tmp_path, _evidence("a"), _evidence("b"))
    _run(tmp_path, [log], gh)
    assert [cmd[1] for cmd in gh.writes] == ["create", "comment"]


def test_an_open_ticket_of_the_same_cause_gets_a_comment(tmp_path: Path) -> None:
    gh = FakeGh()
    _run(tmp_path, [_log(tmp_path, _evidence("a"))], gh)
    _run(tmp_path, [_log(tmp_path, _evidence("b", at="2030-01-01 11:00:00"), name="other.jsonl")], gh)
    assert gh.writes[1][1:3] == ["comment", "901"]


def test_a_closed_ticket_suppresses_its_records_but_takes_no_new_ones(tmp_path: Path) -> None:
    gh = FakeGh()
    log = _log(tmp_path, _evidence("a"))
    _run(tmp_path, [log], gh)
    gh.issues[901]["state"] = "CLOSED"
    (tmp_path / "state.json").unlink()
    _run(tmp_path, [log], gh)
    assert len(gh.writes) == 1
    _log(tmp_path, _evidence("a"), _evidence("b", at="2030-01-01 11:00:00"))
    _run(tmp_path, [log], gh)
    assert [cmd[1] for cmd in gh.writes] == ["create", "create"]


def test_the_daily_cap_defers_new_tickets_to_the_next_day(tmp_path: Path) -> None:
    gh = FakeGh()
    log = _log(tmp_path, _evidence("a"), _evidence("b", errors=1))
    report = _run(tmp_path, [log], gh, cap=1)
    _run(tmp_path, [log], gh, cap=1)
    assert len(gh.writes) == 1
    assert any(line.startswith("[보류]") for line in report)
    _run(tmp_path, [log], gh, cap=1, now=DAY2)
    assert len(gh.writes) == 2


def test_dry_run_prints_the_plan_and_writes_nothing(tmp_path: Path) -> None:
    gh = FakeGh()
    report = _run(tmp_path, [_log(tmp_path, _evidence("a"))], gh, apply=False)
    assert gh.writes == []
    assert not (tmp_path / "state.json").exists()
    assert any(line.startswith("[예행] create guidance-gave_up") for line in report)


def test_a_failed_write_is_reported_and_retried(tmp_path: Path) -> None:
    gh = FakeGh(fail_on="원인 tool")
    log = _log(tmp_path, _evidence("a", errors=1), _evidence("b"))
    report = _run(tmp_path, [log], gh)
    assert any(line.startswith("[실패]") and "HTTP 502" in line for line in report)
    assert len(gh.issues) == 1
    gh.fail_on = ""
    _run(tmp_path, [log], gh)
    assert len(gh.issues) == 2


def test_writing_needs_the_apply_flag_and_runs_only_gh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    gh = FakeGh()

    def fake(cmd: list[str]) -> str:
        assert cmd[0] == "gh"
        assert cmd[-2] == "-R"
        return gh(cmd[1:-2])

    monkeypatch.setattr(agent_bus_issue_bridge, "subprocess_runner", fake)
    argv = ["--log", str(_log(tmp_path, _evidence("a"))), "--state", str(tmp_path / "state.json")]
    assert tickets.main(argv) == 0
    assert gh.writes == []
    assert "[예행]" in capsys.readouterr().out
    assert tickets.main([*argv, "--apply"]) == 0
    assert len(gh.writes) == 1


def test_gh_failure_is_the_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(cmd: list[str]) -> str:
        assert cmd[0] == "gh"
        raise GhError("HTTP 401")

    monkeypatch.setattr(agent_bus_issue_bridge, "subprocess_runner", fake)
    argv = ["--log", str(_log(tmp_path, _evidence("a"))), "--state", str(tmp_path / "state.json")]
    assert tickets.main(argv) == 1


def test_a_missing_log_is_an_error(tmp_path: Path) -> None:
    assert tickets.main(["--log", str(tmp_path / "none.jsonl")]) == 1
