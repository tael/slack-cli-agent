"""The lookup-failure re-query is demanded only for items the question asked about."""
from __future__ import annotations

import io
import json
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from slack_cli_agent.guard import asked_check, finish_hook
from slack_cli_agent.guard.finish_checks import Turn

pytestmark = pytest.mark.usefixtures("quality_rules_block")

QUESTION = "[07:20:13 소유자]\n머지된 PR 2개가 운영 코드에 반영됐는지 알려줘"
UNASKED = "- 반영 뒤 실제 속도 효과는 확인 못 함"
ASKED = "- #2 의 운영 코드 반영 여부는 확인 못 함"


class _Judge:
    def __init__(self, asked: Sequence[str] | None) -> None:
        self.asked = None if asked is None else list(asked)
        self.seen: list[tuple[str, list[str]]] = []
        self.status = "ok"
        self.elapsed = 0.1

    def __call__(self, request: str, lines: Sequence[str]) -> list[str] | None:
        self.seen.append((request, list(lines)))
        return self.asked


class _Verifier:
    def __init__(self, claims: list[str]) -> None:
        self.claims = claims
        self.left: list[str] = []
        self.status = "ok"
        self.elapsed = 0.1

    def __call__(self, answer: str, evidence: str) -> list[str]:
        return self.claims


def _stop(
    monkeypatch, tmp_path: Path, answer: str, judge: _Judge, claims: Sequence[str] = (),
    modes: str | None = "gave_up=block",
) -> dict[str, Any]:
    transcript = tmp_path / "t.jsonl"
    rows = [
        {"type": "user", "uuid": "u1", "message": {"role": "user", "content": QUESTION}},
        {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "gh pr list"}},
            {"type": "text", "text": answer}]}},
        {"type": "user", "uuid": "r1", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "c1", "content": "#1 #2"}]}},
    ]
    transcript.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    monkeypatch.setenv("FINISH_HOOK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("SCA_FINISH_VERIFY", "1" if claims else "0")
    if modes is None:
        monkeypatch.delenv("SCA_FINISH_RULE_MODES", raising=False)
    else:
        monkeypatch.setenv("SCA_FINISH_RULE_MODES", modes)
    monkeypatch.setattr(finish_hook, "_make_asked_judge", lambda: judge)
    monkeypatch.setattr(finish_hook, "ModelClaimVerifier", lambda **kwargs: _Verifier(list(claims)))
    payload = {"session_id": "s", "transcript_path": str(transcript), "last_assistant_message": answer}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    finish_hook.main(["x"])
    text = out.getvalue().strip()
    return json.loads(text) if text else {}


@pytest.mark.parametrize("modes", [None, "offer=log"])
def test_lookup_failure_is_only_recorded_and_the_judge_is_not_called(monkeypatch, tmp_path, modes):
    judge = _Judge([ASKED])
    assert _stop(monkeypatch, tmp_path, ASKED, judge, modes=modes) == {}
    assert judge.seen == []
    state = tmp_path / "state"
    assert not (state / "finish-hook-asked.jsonl").exists()
    rows = [json.loads(line) for line in (state / "finish-hook-verify.jsonl").read_text("utf-8").splitlines()]
    assert [f["name"] for row in rows for f in row.get("logged", [])] == ["gave_up"]


def test_unasked_unverified_item_does_not_force_a_requery(monkeypatch, tmp_path):
    judge = _Judge([])
    assert _stop(monkeypatch, tmp_path, UNASKED, judge) == {}
    request, lines = judge.seen[0]
    assert request.startswith("머지된 PR 2개") and lines == [UNASKED]
    log = (tmp_path / "state" / "finish-hook-asked.jsonl").read_text(encoding="utf-8")
    assert json.loads(log.splitlines()[-1])["asked"] == 0


def test_asked_unverified_item_still_forces_a_requery_for_that_item_only(monkeypatch, tmp_path):
    out = _stop(monkeypatch, tmp_path, f"{ASKED}\n{UNASKED}", _Judge([ASKED]))
    assert out["decision"] == "block"
    assert ASKED in out["reason"] and UNASKED not in out["reason"]


def test_judge_failure_keeps_the_requery(monkeypatch, tmp_path):
    assert _stop(monkeypatch, tmp_path, UNASKED, _Judge(None))["decision"] == "block"


def test_asserted_fact_evidence_check_still_fires(monkeypatch, tmp_path):
    claim = "PR 3/3 건 반영됨"
    out = _stop(monkeypatch, tmp_path, f"{claim}\n{UNASKED}", _Judge([]), claims=[f"{claim} (근거 없음)"])
    assert out["decision"] == "block" and "3/3" in out["reason"]
    assert "조회 실패" not in out["reason"]


def test_judge_is_not_called_without_a_lookup_failure(monkeypatch, tmp_path):
    judge = _Judge([])
    _stop(monkeypatch, tmp_path, "둘 다 반영됨", judge)
    assert judge.seen == []


def test_unverified_lines_skips_quoted_text():
    turn = Turn(answer=f"{UNASKED}\n- 반영됨\n- 오류 문구 \"확인 못 함\" 를 그대로 옮김")
    assert asked_check.unverified_lines(turn) == [UNASKED]


def _runner(stdout: str):
    def run(cmd, **kwargs):
        return SimpleNamespace(stdout=stdout)
    return run


def _result(*rows: tuple[int, bool]) -> str:
    results = [{"n": n, "value": "v", "asked": asked} for n, asked in rows]
    return json.dumps({"type": "result", "structured_output": {"results": results}})


@pytest.mark.parametrize(("stdout", "expected"), [
    (_result((1, False), (2, True)), ["둘"]),
    (_result((1, False), (2, False)), []),
    (_result((1, False)), ["둘"]),
    ("no json", None),
    ('{"type": "result", "structured_output": {"other": 1}}', None),
])
def test_judge_reads_the_verdict_per_line(stdout: str, expected: list[str] | None):
    judge = asked_check.AskedJudge(runner=_runner(stdout), executable="claude", env={})
    assert judge("질문", ["하나", "둘"]) == expected


def test_judge_is_told_that_a_note_beside_the_missing_value_is_not_a_value():
    sent: list[str] = []

    def run(cmd, **kwargs):
        sent.append(kwargs["input"])
        return SimpleNamespace(stdout=_result((1, False)))

    asked_check.AskedJudge(runner=run, executable="claude", env={})("질문", ["효과는 확인 못 함. 순위는 내 판단임"])
    assert "확인하지 못했다고 말한 값만" in sent[0] and "내 판단이라는 밝힘" in sent[0]
