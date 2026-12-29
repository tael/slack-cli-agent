"""Unfounded cautions are found in posted answers, grounded ones are not, and the evaluation reruns only on change."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

TOOLS = Path(__file__).resolve().parents[2] / "tools"
sys.path.insert(0, str(TOOLS))

tool = importlib.import_module("answer_caveats")
evaluation = importlib.import_module("answer_eval")
rank = importlib.import_module("improvement_rank")

CASE = json.loads((TOOLS / "answer_cases.jsonl").read_text(encoding="utf-8").splitlines()[0])
AT = 1_800_000_000.0


def _row(answer: str, question: str = "사양을 알려줘", **extra: object) -> dict[str, object]:
    return {"kind": "request", "channel": "C1", "thread_ts": "1.0", "message_ts": "1.0", "at": AT,
            "posted": True, "question": question, "answer": answer, **extra}


def test_the_recorded_bad_answer_is_found_and_the_good_one_is_not() -> None:
    asked = evaluation.user_words(CASE)
    assert {code for code, _ in tool.caveats(CASE["bad"], asked)} == {"ownership", "policy", "redaction", "consent"}
    assert tool.caveats(CASE["good"], asked) == []


@pytest.mark.parametrize(("answer", "question"), [
    ("약관 11.1 위반에 해당할 수 있어 계정이 제한될 수 있음", "자동으로 보내줘"),
    ("약관상 문제가 될 수 있음", "이 방법이 약관에 걸려?"),
    ("근거 없는 \"보안 정책상 확인 필요\" 문구를 지웠음", "고쳐줘"),
])
def test_a_grounded_or_asked_for_caution_is_not_a_finding(answer: str, question: str) -> None:
    assert tool.caveats(answer, question) == []


@pytest.mark.parametrize("answer", [
    "- 예시 : 사내 규정 문답은 RAG, 상담 문의를 정해진 라벨로 분류하는 일은 파인튜닝",
    "사내 규정 검색과 고객 문의 분류는 서로 다른 과제임",
    "약관 검색 봇은 고객 문의 유형을 먼저 모은다",
])
def test_an_inquiry_named_as_a_thing_is_not_advice(answer: str) -> None:
    assert tool.caveats(answer, "차이를 알려줘") == []


@pytest.mark.parametrize("answer", [
    "사내 정책은 담당 부서에 문의",
    "사내 정책은 담당 부서에 문의.",
    "회사 규정은 인사팀에 문의하세요",
    "보안 정책상 담당자 문의 필요",
    "사내 규정은 담당 부서 문의를 권장함",
    "회사 정책이 있으니 문의 후 설치",
])
def test_advice_to_ask_about_a_policy_is_a_finding(answer: str) -> None:
    assert [code for code, _ in tool.caveats(answer, "설치해줘")] == ["policy"]


def test_redaction_advice_for_a_photo_is_a_finding() -> None:
    assert [code for code, _ in tool.caveats("제품 키나 계정 정보는 가리고 촬영", "필요한 걸 말해")] == ["redaction"]


def test_posted_findings_reach_the_ranking_without_their_text(tmp_path: Path) -> None:
    rows = [_row("약관 위반일 수 있으니 확인 필요"), _row("약관 위반일 수 있으니 확인 필요", posted=False)]
    (tmp_path / "audit.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    events, _ = rank.load_events(tmp_path)
    assert [e.cause for e in events] == ["answer_caveat/legal"]
    found = tool.posted_findings(tmp_path)
    assert (tool.record(tmp_path, found), tool.record(tmp_path, found)) == (1, 0)
    assert "약관 위반" not in tool.summary(found, AT + 1)


def test_the_judge_adds_only_sentences_the_answer_holds() -> None:
    def ask(prompt: str, schema: dict[str, Any], model: str) -> dict[str, Any]:
        return {"sentences": ["맡길 문서 작업과 쓰는 프로그램", "답에 없는 문장"]}

    assert evaluation.grade(CASE, CASE["good"], ask) == ["judge: 맡길 문서 작업과 쓰는 프로그램"]


def test_a_judge_that_fails_is_not_a_pass() -> None:
    def ask(prompt: str, schema: dict[str, Any], model: str) -> dict[str, Any]:
        raise ValueError("no_json")

    with pytest.raises(evaluation.NotGraded):
        evaluation.grade(CASE, CASE["good"], ask)


def test_graded_instructions_are_not_graded_again_and_errors_stop_after_three() -> None:
    error = {"fingerprint": "a", "status": "error"}
    assert evaluation.due([error, error], "a")
    assert not evaluation.due([error, error, error], "a")
    assert not evaluation.due([{"fingerprint": "a", "status": "failed"}], "a")
    assert evaluation.due([{"fingerprint": "a", "status": "passed"}], "b")
