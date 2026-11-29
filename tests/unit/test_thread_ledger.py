from __future__ import annotations

import json
from pathlib import Path

from slack_cli_agent.core.thread_ledger import ThreadLedger

CH = "C1"
TH = "100.0"
BASE = 1_700_000_000


def _ts(n: int) -> str:
    return f"{BASE + n * 60}.000100"


def _add(led: ThreadLedger, n: int, question: str = "q", answer: str = "a") -> None:
    led.append(CH, TH, ts=_ts(n), asker="U1", question=question, answer=answer)


def _file(root: Path) -> Path:
    return root / f"{CH}_{TH}.jsonl"


def test_append_and_render(tmp_path: Path) -> None:
    led = ThreadLedger(tmp_path / "sub")
    _add(led, 0, "질문 하나", "첫 줄\n\n중간\n\n마지막 문단")
    row = json.loads(_file(tmp_path / "sub").read_text(encoding="utf-8"))
    assert row["head"] == "첫 줄"
    assert row["tail"] == "마지막 문단"
    out = led.render(CH, TH)
    assert out.splitlines()[0].startswith("[작업 장부 : 이 스레드의 지난 요청과 답 요지 1턴.")
    assert "요청 : 질문 하나 / 답 : 첫 줄 / 끝 : 마지막 문단" in out
    assert "- 07:13 " in out


def test_same_head_and_tail_clears_tail(tmp_path: Path) -> None:
    led = ThreadLedger(tmp_path)
    _add(led, 0, answer="한 줄만")
    assert json.loads(_file(tmp_path).read_text(encoding="utf-8"))["tail"] == ""
    assert "끝 :" not in led.render(CH, TH)


def test_same_ts_overwrites(tmp_path: Path) -> None:
    led = ThreadLedger(tmp_path)
    _add(led, 0, answer="old")
    _add(led, 1, answer="mid")
    _add(led, 0, answer="new")
    rows = [json.loads(x) for x in _file(tmp_path).read_text(encoding="utf-8").splitlines()]
    assert [r["head"] for r in rows] == ["new", "mid"]


def test_max_entries_drops_oldest(tmp_path: Path) -> None:
    led = ThreadLedger(tmp_path, max_entries=3)
    for i in range(5):
        _add(led, i, answer=f"a{i}")
    rows = [json.loads(x) for x in _file(tmp_path).read_text(encoding="utf-8").splitlines()]
    assert [r["head"] for r in rows] == ["a2", "a3", "a4"]


def test_markers_and_stats_removed(tmp_path: Path) -> None:
    led = ThreadLedger(tmp_path)
    answer = "[[ASK]]\n본문 첫줄\n\n끝 문단\n[[WATCH: x]]\n> 걸린 시간 3초\n> 토큰 10\n> 사용한 도구"
    _add(led, 0, answer=answer)
    row = json.loads(_file(tmp_path).read_text(encoding="utf-8"))
    assert row["head"] == "본문 첫줄"
    assert row["tail"] == "끝 문단"


def test_length_limits(tmp_path: Path) -> None:
    led = ThreadLedger(tmp_path)
    _add(led, 0, question="q" * 900, answer="h" * 900 + "\n\n" + "t" * 900)
    row = json.loads(_file(tmp_path).read_text(encoding="utf-8"))
    assert (len(row["question"]), len(row["head"]), len(row["tail"])) == (500, 300, 500)


def test_render_omits_middle_and_keeps_latest(tmp_path: Path) -> None:
    led = ThreadLedger(tmp_path)
    for i in range(10):
        _add(led, i, question=f"질문{i}", answer=f"답{i}")
    out = led.render(CH, TH, max_chars=300)
    assert "턴 생략]" in out
    assert "질문0" in out and "질문2" in out and "질문9" in out and "질문8" in out
    assert "질문3" not in out


def test_render_fills_budget_with_newest_middle_turns(tmp_path: Path) -> None:
    led = ThreadLedger(tmp_path)
    for i in range(30):
        _add(led, i, question=f"질문{i:02d}", answer=f"답{i:02d}")
    out = led.render(CH, TH, max_chars=900)
    assert len(out) <= 900
    assert "질문00" in out and "질문29" in out and "질문28" in out
    assert "질문03" not in out
    lines = out.splitlines()
    gap = next(i for i, x in enumerate(lines) if "턴 생략]" in x)
    assert all("질문" in x for x in lines[gap + 1:])


def test_render_date_change(tmp_path: Path) -> None:
    led = ThreadLedger(tmp_path)
    _add(led, 0)
    led.append(CH, TH, ts=f"{BASE + 2 * 86400}.0", asker="U1", question="q", answer="a")
    lines = led.render(CH, TH).splitlines()
    assert lines[1].startswith("- 07:")
    assert lines[2].startswith("- 11-17 ") or lines[2].startswith("- 11-16 ")


def test_corrupt_lines_skipped(tmp_path: Path) -> None:
    led = ThreadLedger(tmp_path)
    _add(led, 0, answer="good")
    with _file(tmp_path).open("a", encoding="utf-8") as fh:
        fh.write("{broken\n[1,2]\n")
    out = led.render(CH, TH)
    assert "답 : good" in out
    _add(led, 1, answer="next")
    assert len(_file(tmp_path).read_text(encoding="utf-8").splitlines()) == 2


def test_empty_record_renders_empty(tmp_path: Path) -> None:
    led = ThreadLedger(tmp_path)
    assert led.render(CH, TH) == ""
    _file(tmp_path).write_text("", encoding="utf-8")
    assert led.render(CH, TH) == ""


def test_io_errors_swallowed(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    led = ThreadLedger(blocker / "sub")
    _add(led, 0)
    assert led.render(CH, TH) == ""
