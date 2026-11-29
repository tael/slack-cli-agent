from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import ClassVar

TOOL = Path(__file__).resolve().parents[2] / "tools" / "backfill_thread_ledger.py"
spec = importlib.util.spec_from_file_location("backfill_thread_ledger", TOOL)
assert spec and spec.loader
tool = importlib.util.module_from_spec(spec)
sys.modules["backfill_thread_ledger"] = tool
spec.loader.exec_module(tool)

THREAD = "100.1"


def _section(hhmm: str, thread: str, question: str, answer: str, status: str = "성공") -> str:
    return (
        f"## {hhmm} KST · {status}\n\n- 질문자 : U1\n- 스레드 : {thread}\n- 소요 : 1초\n\n"
        f"### 질문\n\n{question}\n\n### 응답\n\n{answer}\n\n"
        "> 걸린 시간 : 1초\n> 캐시 적중률 : 1퍼센트\n\n"
    )


def _archive(tmp_path: Path) -> Path:
    (tmp_path / "2026-01-02.md").write_text(
        _section("09:00", THREAD, "q3", "a3"), encoding="utf-8"
    )
    (tmp_path / "2026-01-01.md").write_text(
        _section("10:00", THREAD, "q1", "a1\n\n## 제목\n\n본문")
        + _section("10:00", THREAD, "q2", "a2")
        + _section("10:01", "999.9", "other", "x")
        + _section("10:02", THREAD, "failed", "x", status="실패"),
        encoding="utf-8",
    )
    return tmp_path


class FakeLedger:
    calls: ClassVar[list[tuple]] = []

    def __init__(self, root: Path) -> None:
        self.root = root

    def append(self, channel, thread_ts, *, ts, asker, question, answer) -> None:
        FakeLedger.calls.append((channel, thread_ts, ts, asker, question, answer))


def test_parse_order_and_filters(tmp_path):
    turns = tool.collect_turns(_archive(tmp_path), THREAD)
    assert [t.question for t in turns] == ["q1", "q2", "q3"]
    assert len({t.ts for t in turns}) == 3
    assert int(turns[1].ts) == int(turns[0].ts) + 1
    assert turns[0].asker == "U1"


def test_heading_in_answer_does_not_split(tmp_path):
    turns = tool.collect_turns(_archive(tmp_path), THREAD)
    assert turns[0].answer == "a1\n\n## 제목\n\n본문"
    assert "걸린 시간" not in turns[0].answer


def test_ts_is_kst_epoch(tmp_path):
    turns = tool.collect_turns(_archive(tmp_path), THREAD)
    assert turns[0].ts == "1767229200"


def test_run_appends_to_injected_ledger(tmp_path):
    FakeLedger.calls = []
    count = tool.run(
        _archive(tmp_path), "C1", THREAD, tmp_path / "ledger",
        dry_run=False, ledger_factory=FakeLedger, out=lambda _: None,
    )
    assert count == 3
    assert [c[4] for c in FakeLedger.calls] == ["q1", "q2", "q3"]
    assert all(c[0] == "C1" and c[1] == THREAD for c in FakeLedger.calls)


def test_dry_run_prints_summary_without_ledger(tmp_path):
    lines: list[str] = []
    count = tool.run(
        _archive(tmp_path), "C1", THREAD, None, dry_run=True, out=lines.append
    )
    assert count == 3
    assert "3" in lines[0]
    assert len(lines) == 1 + 3 + 3
