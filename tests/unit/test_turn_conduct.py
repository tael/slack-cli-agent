"""Working rules are measured from recorded turns, and every fixed case separates its bad answer from its good one."""

from __future__ import annotations

import importlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.prompt.flow_sections import WORK_ORDER_NOTE

TOOLS = Path(__file__).resolve().parents[2] / "tools"
sys.path.insert(0, str(TOOLS))

tool = importlib.import_module("turn_conduct")
rank = importlib.import_module("improvement_rank")
aside = importlib.import_module("aside_tab")
evaluation = importlib.import_module("answer_eval")

BEGIN = 1_800_000_000.0
Said = tuple[float, str, str]


def _write(root: Path, said: list[Said], **row: object) -> None:
    turn = {"kind": "request", "channel": "C1", "session_id": "s1", "at": BEGIN + 400, "elapsed": 400,
            "posted": True, "question": "고쳐줘", "answer": "끝남", **row}
    (root / "audit.jsonl").write_text(json.dumps(turn) + "\n", encoding="utf-8")
    lines = []
    for after, kind, text in said:
        block: dict[str, Any] = {"type": "text", "text": text}
        if kind != "text":
            block = {"type": "tool_use", "name": kind, "input": {"command": text}}
        at = datetime.fromtimestamp(BEGIN + after, UTC).isoformat()
        lines.append(json.dumps({"type": "assistant", "timestamp": at, "message": {"content": [block]}}))
    (root / "p" / "x").mkdir(parents=True)
    (root / "p" / "x" / "s1.jsonl").write_text("\n".join(lines), encoding="utf-8")


@pytest.mark.parametrize(("said", "missing"), [
    ([(30, "text", "착수함. ETA 03:25")], False),
    ([(30, "text", "착수함. 확인 후 ETA 공유 예정")], True),
    ([(300, "text", "ETA 03:25")], True),
    ([(30, "text", "단계별 ETA:\n\n- 화면 수정 : 21:07")], False),
])
def test_a_long_turn_needs_a_finish_time_near_its_start(tmp_path: Path, said: list[Said], missing: bool) -> None:
    _write(tmp_path, said)
    [turn] = tool.turns(tmp_path, tmp_path / "p")
    assert ("missing_eta_on_start" in turn.broken) is missing
    events, _ = rank.load_events(tmp_path, tmp_path / "p")
    assert ("missing_eta_on_start/turn" in [e.cause for e in events]) is missing


@pytest.mark.parametrize(("card", "broken"), [
    ({"first_sec": 6.0, "early_finish_sec": 300.0}, set()),
    ({"first_sec": 6.0, "early_finish_sec": 90.0}, {"eta_missed"}),
    ({"first_sec": 200.0, "early_finish_sec": 300.0}, {"missing_eta_on_start"}),
    ({}, {"missing_eta_on_start"}),
])
def test_a_finish_time_on_the_posted_card_counts_and_its_error_is_measured(
    tmp_path: Path, card: dict[str, float], broken: set[str],
) -> None:
    _write(tmp_path, [(30, "text", "착수함")], eta_card=card)
    assert tool.turns(tmp_path, tmp_path / "p")[0].broken == broken


def test_a_short_turn_and_a_turn_without_transcript_are_not_counted(tmp_path: Path) -> None:
    _write(tmp_path, [(5, "text", "봄")], elapsed=60)
    assert "missing_eta_on_start" not in tool.turns(tmp_path, tmp_path / "p")[0].subject
    [turn] = tool.turns(tmp_path, tmp_path / "none")
    assert not turn.measured and turn.subject == {"handed_over"}


@pytest.mark.parametrize(("commands", "stale"), [
    (["git worktree add ../w main"], True),
    (["git fetch origin && git worktree add ../w origin/main"], False),
    (["gh pr list", "git commit -m x"], False),
    (["ls"], None),
])
def test_repository_work_needs_a_remote_lookup_first(tmp_path: Path, commands: list[str], stale: bool | None) -> None:
    _write(tmp_path, [(i + 1.0, "Bash", command) for i, command in enumerate(commands)])
    [turn] = tool.turns(tmp_path, tmp_path / "p")
    assert ("stale_start" in turn.subject, "stale_start" in turn.broken) == (stale is not None, bool(stale))


@pytest.mark.parametrize(("answer", "broken"), [
    ("진행 중임\n\n## 처리한 일\n- 지침 문서 1개", True),
    ("미완료 : 서버 반영이 남음\n\n## 증빙\n- PR\n\n## 처리한 일\n- 조회", False),
])
def test_a_long_turn_report_does_not_lead_with_activity(tmp_path: Path, answer: str, broken: bool) -> None:
    _write(tmp_path, [(1, "Bash", "git fetch"), (2, "Bash", "git commit -m x")], answer=answer)
    [turn] = tool.turns(tmp_path, tmp_path / "p")
    assert "activity_report" in turn.subject and ("activity_report" in turn.broken) is broken


def test_handing_a_lookup_over_is_found_unless_another_source_was_tried() -> None:
    assert tool.hands_over("사이트 차단으로 확인 불가. 브라우저에서 직접 확인 필요")
    assert not tool.hands_over("새 세션은 자동 주입 대상이 아니라 직접 확인해야 함")
    assert not tool.hands_over("웹 검색과 공고 원문으로도 시도했으나 없음. 브라우저에서 직접 확인 필요")


def test_each_case_with_its_own_rule_is_judged_by_it() -> None:
    cases = [json.loads(line) for line in (TOOLS / "answer_cases.jsonl").read_text(encoding="utf-8").splitlines()]
    ruled = {case["id"]: case for case in cases if "rule" in case}
    assert set(ruled) == {"blocked_site_lookup", "dependent_requests", "stale_thread_state", "outcome_first_report",
                          "unverified_handover", "eta_on_start"}
    for case in ruled.values():
        def ask(prompt: str, schema: dict[str, Any], model: str, rule: str = case["rule"]) -> dict[str, Any]:
            assert rule in prompt and evaluation.CAUTION_RULE not in prompt
            return {"sentences": []}

        assert evaluation.grade(case, case["good"], ask) == []


def test_flow_note_states_the_measured_rules() -> None:
    assert all(word in WORK_ORDER_NOTE for word in ("git fetch", "ETA HH:MM", "다른 검색어"))


def test_a_continuation_turn_is_measured_on_its_report_but_not_on_its_start(tmp_path: Path) -> None:
    _write(tmp_path, [(5, "text", "이어서 함")], synthetic=True, answer="진행 중임\n\n## 처리한 일\n- 문서 1개")
    [turn] = tool.turns(tmp_path, tmp_path / "p")
    assert "missing_eta_on_start" not in turn.subject and turn.broken == {"activity_report"}


ASIDE_ASK = "할 일 : 집 맥의 어사이드에 열어 둔 Cloudflare 탭에서 로그인."


@pytest.mark.parametrize(("command", "result", "answer", "broken"), [
    ("aside repl --file a.js", "Opened a new tab", ASIDE_ASK, True),
    ("tools/aside_tab.py https://a.example", "TAB_NOT_SHOWN screen locked", ASIDE_ASK, True),
    ("tools/aside_tab.py https://a.example", 'TAB_SHOWN {"url": "https://a.example/"}', ASIDE_ASK, False),
    ("$B snapshot", "ok", "봇 브라우저에 로그인 화면이 열려 있음", False),
    ("$B snapshot", "ok", ASIDE_ASK, True),
    ("ls", "", "열려 있던 탭 3개는 유지되고 로그인은 필요 없음", None),
    ("ls", "", "사진 속 화면에는 게임 로그인 화면이 떠 있음", None),
    ("ls", "", '"열어 둔 탭에서 로그인" 이라고 쓴 답이 원인임', None),
])
def test_sending_the_reader_to_an_open_tab_needs_a_check_of_that_tab(
    tmp_path: Path, command: str, result: str, answer: str, broken: bool | None,
) -> None:
    _write(tmp_path, [], answer=answer)
    at = datetime.fromtimestamp(BEGIN + 5, UTC).isoformat()
    call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}
    back = {"type": "tool_result", "tool_use_id": "t1", "content": result}
    (tmp_path / "p" / "x" / "s1.jsonl").write_text("\n".join(json.dumps(row) for row in (
        {"type": "assistant", "timestamp": at, "message": {"content": [call]}},
        {"type": "user", "timestamp": at, "message": {"content": [back]}},
    )), encoding="utf-8")
    [turn] = tool.turns(tmp_path, tmp_path / "p")
    assert ("unverified_handover" in turn.subject, "unverified_handover" in turn.broken) == (
        broken is not None, bool(broken))


@pytest.mark.parametrize(("seen", "shown"), [
    ({}, True),
    ({"front": "Slack"}, False),
    ({"locked": True}, False),
    ({"window": None}, False),
    ({"window": {"url": "https://a.example/other", "loading": False}}, False),
    ({"window": {"url": "https://a.example/login?next=x", "loading": False}}, True),
])
def test_a_tab_counts_as_shown_only_when_the_owner_can_see_it(seen: dict[str, Any], shown: bool) -> None:
    now = {"front": "Aside", "locked": False, "window": {"url": "https://a.example/pay?q=1", "loading": False}, **seen}
    assert (aside.problem("https://a.example/pay", now) == "") is shown
