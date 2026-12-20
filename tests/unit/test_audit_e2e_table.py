from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "audit_e2e_table", Path(__file__).resolve().parents[2] / "tools" / "audit_e2e_table.py",
)
assert _SPEC is not None and _SPEC.loader is not None
tool = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tool)


def _row(total: float, *, question: str = "hi", ok: bool = True, at: float = 100.0, with_e2e: bool = True) -> dict:
    row = {"kind": "request", "at": at, "ok": ok, "question": question, "elapsed": total - 1.0}
    if with_e2e:
        row["e2e_sec"] = {"total_sec": total, "residual_sec": 0.1}
        row["time_breakdown"] = {"model_api_sec": total / 2}
    return row


def test_selects_rows_with_e2e_that_are_ok_recent_and_short() -> None:
    rows = [
        _row(5.0), _row(6.0, ok=False), _row(7.0, at=1.0), _row(8.0, with_e2e=False),
        _row(9.0, question="a long question here"),
    ]
    kept = tool.select(rows, since=50.0, max_question_chars=5)
    assert [row["e2e_sec"]["total_sec"] for row in kept] == [5.0]


def test_table_reports_percentiles_per_key() -> None:
    lines = tool.table([_row(2.0), _row(4.0), _row(6.0)])
    assert "requests: 3" in lines
    assert "e2e_sec.total_sec | 3 | 4.00 | 5.80 | 4.00" in lines
    assert "time_breakdown.model_api_sec | 3 | 2.00 | 2.90 | 2.00" in lines


def test_read_rows_skips_bad_lines_and_other_kinds() -> None:
    lines = [json.dumps(_row(1.0)), "{broken", json.dumps({"kind": "incident"})]
    assert len(list(tool.read_rows(lines))) == 1


def test_main_prints_the_table(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "audit.jsonl"
    log.write_text(json.dumps(_row(3.0, at=4e9)) + "\n", encoding="utf-8")
    assert tool.main(["--log", str(log), "--days", "100000"]) == 0
    assert "e2e_sec.total_sec" in capsys.readouterr().out
