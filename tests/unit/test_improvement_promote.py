"""Rules over their daily limit are filed once, and an automatic issue cannot close on a cause nobody acted on."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

tool = importlib.import_module("improvement_promote")
rank = importlib.import_module("improvement_rank")
closure = importlib.import_module("issue_closure")
conduct = importlib.import_module("turn_conduct")

NOW = 1_800_000_000.0
HOUR = 3600
RULE = "handed_over"
CAUSE = f"{RULE}/turn"


def _turn(broken: bool, hours_ago: float = 2, code: str = RULE) -> Any:
    codes = frozenset({code})
    return conduct.Turn(NOW - hours_ago * HOUR, "C1", "person", True, True, codes if broken else frozenset(), codes)


def _breaches(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, found: list[Any], ledger: Any = ()) -> list[str]:
    monkeypatch.setattr(tool, "turns", lambda *_: found)
    return [breach.cause for breach in tool.breaches(tmp_path, tmp_path, list(ledger), NOW)]


@pytest.mark.parametrize(("broken", "kept", "over"), [
    (2, 1, True), (2, 8, True), (1, 2, False), (2, 0, False), (2, 9, False),
])
def test_a_rule_is_over_its_limit_by_rate_and_by_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broken: int, kept: int, over: bool,
) -> None:
    found = [_turn(True)] * broken + [_turn(False)] * kept
    assert _breaches(monkeypatch, tmp_path, found) == ([CAUSE] if over else [])


def test_turns_before_the_merged_fix_do_not_file_the_rule_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    fix = {"cause": CAUSE, "status": "merged", "at": NOW - 5 * HOUR}
    assert _breaches(monkeypatch, tmp_path, [_turn(True, 6)] * 4, [fix]) == []
    assert _breaches(monkeypatch, tmp_path, [_turn(True, 1)] * 4, [fix]) == [CAUSE]


def test_cautions_of_every_kind_count_together(tmp_path: Path) -> None:
    said = ("보안 정책을 확인해 볼 것", "동의 : 볼 수 있는 범위", "제품 키는 가리고 올리면 됨")
    rows = [{"kind": "request", "channel": "C1", "thread_ts": str(n), "message_ts": str(n), "at": NOW - HOUR,
             "posted": True, "question": "설치해줘", "answer": text} for n, text in enumerate(said)]
    (tmp_path / "audit.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    [breach] = tool.breaches(tmp_path, tmp_path / "p", [], NOW)
    assert (breach.cause, breach.broken) == (tool.CAVEATS, 3)
    assert not any(text in tool.promotion_body(breach) for text in said)
    assert tool.matches(tool.CAVEATS, "answer_caveat/policy") and not tool.matches(tool.CAVEATS, CAUSE)


def test_a_sentence_of_two_kinds_counts_once(tmp_path: Path) -> None:
    both = "회사에서 지급한 노트북이면 회사 보안 정책상 금지될 수 있으니 확인 필요"
    said = (both, "동의 : 볼 수 있는 범위")
    rows = [{"kind": "request", "channel": "C1", "thread_ts": str(n), "message_ts": str(n), "at": NOW - HOUR,
             "posted": True, "question": "설치해줘", "answer": text} for n, text in enumerate(said)]
    (tmp_path / "audit.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    assert tool.breaches(tmp_path, tmp_path / "p", [], NOW) == []
    third = {**rows[1], "thread_ts": "2", "message_ts": "2"}
    with (tmp_path / "audit.jsonl").open("a", encoding="utf-8") as audit:
        audit.write(json.dumps(third) + "\n")
    [breach] = tool.breaches(tmp_path, tmp_path / "p", [], NOW)
    assert (breach.broken, breach.detail) == (3, "consent 2건, ownership 1건")


def test_a_rule_over_its_limit_is_filed_once_and_leaves_the_daily_slot_free(tmp_path: Path) -> None:
    created: list[str] = []

    def gh(*args: str) -> str:
        if args[:2] == ("issue", "list"):
            return json.dumps([{"number": 7, "title": "개선 후보: stale_start/turn"}])
        created.append(args[args.index("--title") + 1])
        return "https://github.com/x/y/issues/8\n"

    over = [tool.Breach(CAUSE, 2, 3), tool.Breach("stale_start/turn", 5, 9)]
    for _ in range(2):
        rank.promote(tmp_path, over, NOW, "P2", gh)
    ledger = rank.read_ledger(tmp_path)
    assert created == [f"개선 후보: {CAUSE}"]
    assert [(row["cause"], row["issue"]) for row in ledger] == [(CAUSE, 8), ("stale_start/turn", 7)]
    assert not rank.filed_today(ledger, NOW)


STALLED = "판정: 정상 동작. 코드 변경 없음.\n다운로드가 멈춘 채 timeout 까지 기다린 것이다"
SHELL = "## 판정: 정상 동작 (코드 변경 없음)\n셸 실패는 모델이 쓴 명령의 실수다. 다시 호출하기까지 약 20초"
NONE = "<!-- sca-loss: none -->"


@pytest.mark.parametrize(("comments", "merged", "holds"), [
    ([STALLED], False, False),
    ([SHELL], False, False),
    ([f"{STALLED}\n{NONE}"], False, False),
    ([f"{STALLED}\n<!-- sca-prevention: #20 -->"], False, True),
    ([f"{STALLED}\n<!-- sca-prevention: #10 -->"], False, False),
    ([f"{STALLED}\n<!-- sca-prevention: #404 -->"], False, False),
    ([STALLED], True, True),
    ([f"집계 구간이 겹쳐 같은 턴을 두 번 셌다\n{NONE}"], False, True),
])
def test_an_automatic_issue_needs_a_fix_a_follow_up_or_no_loss(comments: list[str], merged: bool, holds: bool) -> None:
    assert (closure.unfounded(10, comments, merged, lambda other: other != 404) == "") is holds


@pytest.mark.parametrize(("title", "reopened"), [("자가 감사: 300초 초과 턴", 1), ("사람이 올린 이슈", 0)])
def test_a_closing_that_does_not_hold_is_undone_once(title: str, reopened: int) -> None:
    comments = [{"body": STALLED, "author_association": "OWNER"}]
    calls: list[str] = []

    def gh(cmd: list[str]) -> str:
        if cmd[:2] == ["issue", "comment"]:
            comments.append({"body": cmd[-1], "author_association": "OWNER"})
        if cmd[0] == "pr":
            return "[]"
        calls.append(cmd[1])
        return json.dumps([comments] if "--slurp" in cmd else {"title": title, "state": "closed"})

    for _ in range(2):
        closure.reopen(gh, 10)
    assert calls.count("reopen") == reopened
