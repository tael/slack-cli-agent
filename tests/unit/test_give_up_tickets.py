"""Only give-up records become bd tickets, once, under a daily cap, and only when asked to write."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import give_up_tickets as tickets

from slack_cli_agent.core.timezones import KST

DAY1 = datetime(2030, 1, 1, 12, tzinfo=KST)
DAY2 = datetime(2030, 1, 2, 12, tzinfo=KST)


class FakeBd:
    def __init__(self, fail_on: str = "") -> None:
        self.issues: dict[str, dict[str, Any]] = {}
        self.writes: list[list[str]] = []
        self.fail_on = fail_on

    def __call__(self, cmd: list[str]) -> str:
        if cmd[0] == "list":
            label = cmd[cmd.index("--label") + 1].split(",")
            return json.dumps([
                {"id": key, "description": issue["description"]}
                for key, issue in self.issues.items() if set(label) <= set(issue["labels"])
            ])
        if cmd[:1] == ["comments"] and cmd[1] != "add":
            return json.dumps([{"text": text} for text in self.issues[cmd[1]]["comments"]])
        self.writes.append(cmd)
        if self.fail_on and self.fail_on in " ".join(cmd):
            raise OSError("bd 실패")
        if cmd[0] == "create":
            key = f"sca-t{len(self.issues) + 1:03d}"
            self.issues[key] = {
                "description": cmd[cmd.index("-d") + 1],
                "labels": cmd[cmd.index("-l") + 1].split(","), "comments": [],
            }
            return f"{key}\n"
        self.issues[cmd[2]]["comments"].append(cmd[3])
        return ""


def _evidence(turn: str, klass: str = "give_up", rule: str = "gave_up", **counts: int) -> dict[str, Any]:
    return {
        "t": "2030-01-01 10:00:00", "session": "sess", "candidates": [rule], "turn": turn,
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
    tmp_path: Path, logs: list[Path], bd: FakeBd, *, apply: bool = True, cap: int = 3, now: datetime = DAY1,
) -> list[str]:
    return tickets.run(logs, bd, tmp_path / "state.json", apply=apply, cap=cap, now=now)


def test_undecided_and_honest_records_create_nothing(tmp_path: Path) -> None:
    bd = FakeBd()
    log = _log(tmp_path, _evidence("a", "undecided"), _evidence("b", "honest_report"), _logged("gave_up", "x"))
    report = _run(tmp_path, [log], bd)
    assert bd.writes == []
    assert "give_up 0" in report[0]
    assert "undecided 1" in report[0]
    assert "honest_report 1" in report[0]


def test_a_give_up_creates_one_labelled_ticket(tmp_path: Path) -> None:
    bd = FakeBd()
    _run(tmp_path, [_log(tmp_path, _evidence("a"), _evidence("b"))], bd)
    [cmd] = bd.writes
    assert cmd[0] == "create"
    assert cmd[cmd.index("-l") + 1] == "self-improve,cause-guidance-gave_up"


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
    bd = FakeBd()
    _run(tmp_path, [_log(tmp_path, _evidence("a"), _evidence("a", "honest_report", main_lookups=1))], bd)
    assert bd.writes == []


def test_the_answer_wording_stays_out_of_the_ticket(tmp_path: Path) -> None:
    bd = FakeBd()
    _run(tmp_path, [_log(tmp_path, _logged("gave_up", "비밀 문구 확인 못 함"), _evidence("a"))], bd)
    assert "비밀" not in " ".join(bd.writes[0])


def test_a_second_run_writes_nothing(tmp_path: Path) -> None:
    bd = FakeBd()
    log = _log(tmp_path, _evidence("a"))
    _run(tmp_path, [log], bd)
    _run(tmp_path, [log], bd)
    assert len(bd.writes) == 1


def test_a_lost_state_file_does_not_duplicate(tmp_path: Path) -> None:
    bd = FakeBd()
    log = _log(tmp_path, _evidence("a"))
    _run(tmp_path, [log], bd)
    (tmp_path / "state.json").unlink()
    _run(tmp_path, [log], bd)
    _log(tmp_path, _evidence("a"), _evidence("b"))
    _run(tmp_path, [log], bd)
    (tmp_path / "state.json").unlink()
    _run(tmp_path, [log], bd)
    assert [cmd[0] for cmd in bd.writes] == ["create", "comments"]


def test_an_open_ticket_of_the_same_cause_gets_a_comment(tmp_path: Path) -> None:
    bd = FakeBd()
    log = _log(tmp_path, _evidence("a"))
    _run(tmp_path, [log], bd)
    _run(tmp_path, [_log(tmp_path, _evidence("b"), name="other.jsonl")], bd)
    assert bd.writes[1][:3] == ["comments", "add", "sca-t001"]


def test_the_daily_cap_defers_new_tickets_to_the_next_day(tmp_path: Path) -> None:
    bd = FakeBd()
    log = _log(tmp_path, _evidence("a"), _evidence("b", errors=1))
    report = _run(tmp_path, [log], bd, cap=1)
    _run(tmp_path, [log], bd, cap=1)
    assert len(bd.writes) == 1
    assert any(line.startswith("[보류]") for line in report)
    _run(tmp_path, [log], bd, cap=1, now=DAY2)
    assert len(bd.writes) == 2


def test_dry_run_prints_the_plan_and_writes_nothing(tmp_path: Path) -> None:
    bd = FakeBd()
    report = _run(tmp_path, [_log(tmp_path, _evidence("a"))], bd, apply=False)
    assert bd.writes == []
    assert not (tmp_path / "state.json").exists()
    assert any(line.startswith("[예행] create guidance-gave_up") for line in report)


def test_a_failed_write_is_reported_and_retried(tmp_path: Path) -> None:
    bd = FakeBd(fail_on="cause-tool")
    log = _log(tmp_path, _evidence("a", errors=1), _evidence("b"))
    report = _run(tmp_path, [log], bd)
    assert any(line.startswith("[실패]") for line in report)
    assert len(bd.issues) == 1
    bd.fail_on = ""
    _run(tmp_path, [log], bd)
    assert len(bd.issues) == 2


def test_writing_needs_the_apply_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    bd = FakeBd()
    monkeypatch.setattr(tickets, "subprocess_runner", lambda cmd, cwd=None: bd(cmd[1:]))
    argv = ["--log", str(_log(tmp_path, _evidence("a"))), "--state", str(tmp_path / "state.json")]
    assert tickets.main(argv) == 0
    assert bd.writes == []
    assert "[예행]" in capsys.readouterr().out
    assert tickets.main([*argv, "--apply"]) == 0
    assert len(bd.writes) == 1


def test_a_missing_log_is_an_error(tmp_path: Path) -> None:
    assert tickets.main(["--log", str(tmp_path / "none.jsonl")]) == 1
