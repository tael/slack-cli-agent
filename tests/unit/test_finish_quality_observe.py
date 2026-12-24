"""Quality rules only record by default; unverified change and completion claims still block."""

from __future__ import annotations

import json
import stat
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.guard import (
    codex_finish_review,
    finish_hook,
    finish_modes,
    lite_change,
    pending_ledger,
    plan_prestart,
)
from slack_cli_agent.guard import finish_review as fr
from slack_cli_agent.guard.finish_checks import ToolCall, Turn
from slack_cli_agent.guard.review_rules import ENFORCED_RULES, MODE_LOG, RULES
from slack_cli_agent.storage.stop_outcome import OUTCOME_ALLOW, OUTCOME_BLOCK

OFFER = "로그 두 건을 봤다.\n원하시면 나머지도 이어서 확인해 볼게요"
LONG = OFFER + "\n" + "서버 12대의 응답 시간은 340ms 이다. " * 20
DONE = "작업을 완료함."
FIXED = "설정을 고쳐서 재발 방지함."
EDIT = {"type": "assistant", "message": {"id": "m1", "content": [
    {"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "/work/app.py", "new_string": "x"}},
]}}


class _Judge:
    def __init__(self, claims: list[str], left: list[str]) -> None:
        self.claims, self.left, self.status, self.elapsed = claims, left, "ok", 0.1

    def __call__(self, answer: str, evidence: str) -> list[str]:
        return self.claims


class _PlanJudge:
    status, elapsed = "ok", 0.1

    def __call__(self, checks: Any, answer: str, evidence: str) -> list[dict[str, Any]]:
        return [{"what": c["what"], "verdict": "미충족", "basis": "", "marked_unconfirmed": False} for c in checks]


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Runs one Stop in process with inline model judges forbidden; `jobs` holds the detached ones."""
    jobs: list[dict[str, Any]] = []
    for name in ("SCA_FINISH_QUALITY_MODE", "SCA_FINISH_RULE_MODES", "SCA_FINISH_VERIFY", "SCA_PLAN_OUTPUT_CHECK"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FINISH_HOOK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("TURN_DEADLINE_MONO", str(time.monotonic() + 10_000))
    monkeypatch.setenv("TURN_TIER", "owner_trusted")

    def forbidden(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a model judge ran on the Stop path")

    monkeypatch.setattr(finish_hook, "ModelClaimVerifier", forbidden)
    monkeypatch.setattr(finish_hook, "_make_plan_check_judge", forbidden)
    monkeypatch.setattr(finish_hook, "_spawn_left_judge", lambda *_a: None)
    monkeypatch.setattr(finish_hook, "_spawn_observed_judge", lambda _state, job: jobs.append(dict(job)))

    def run(answer: str, *rows: dict[str, Any]) -> tuple[dict[str, Any], str]:
        transcript = tmp_path / "t.jsonl"
        first = {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "확인해줘"}}
        transcript.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in (first, *rows)), encoding="utf-8")
        return finish_hook._review_stop({
            "session_id": "s1", "transcript_path": str(transcript), "last_assistant_message": answer,
        })

    return SimpleNamespace(run=run, jobs=jobs)


def _rows(state: Path, name: str = "finish-hook-verify.jsonl") -> list[dict[str, Any]]:
    path = state / name
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _logged(state: Path) -> set[str]:
    return {item["name"] for row in _rows(state) for item in row.get("logged", [])}


def test_every_rule_outside_the_enforced_two_only_records() -> None:
    modes = finish_modes.resolve_rule_modes({})
    assert {"fix_unverified", "done_without_evidence"} == ENFORCED_RULES
    assert set(modes) == {spec.name for spec in RULES} - ENFORCED_RULES
    assert set(modes.values()) == {MODE_LOG}


def test_quality_finding_passes_and_is_recorded(hook: Any, tmp_path: Path) -> None:
    assert hook.run(OFFER) == ({}, OUTCOME_ALLOW)
    assert "offer" in _logged(tmp_path / "state")


def test_model_verify_leaves_the_stop_path(hook: Any) -> None:
    assert hook.run(LONG) == ({}, OUTCOME_ALLOW)
    assert [(j["verify"], j["ask_left"]) for j in hook.jobs] == [(True, True)]


@pytest.mark.parametrize(("answer", "rows", "rule"), [
    (DONE, (), "done_without_evidence"), (FIXED, (EDIT,), "fix_unverified"),
])
def test_enforced_rules_still_block(hook: Any, tmp_path: Path, answer: str, rows: Any, rule: str) -> None:
    result, outcome = hook.run(answer + "\n" + LONG, *rows)
    assert (result["decision"], outcome) == ("block", OUTCOME_BLOCK)
    assert any(rule in row.get("findings", []) for row in _rows(tmp_path / "state"))
    assert "원하시면" not in result["reason"] and hook.jobs == []


def test_change_blocks_do_not_read_the_quality_mode(hook: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plan_prestart, "late_change_block", lambda _path: "늦은 변경 계획")
    assert hook.run("확인함.")[0] == {"decision": "block", "reason": "늦은 변경 계획"}
    monkeypatch.setattr(finish_hook, "_lite_skips_review", lambda *_a: True)
    monkeypatch.setattr(lite_change, "change_target", lambda _plan: "/work/app.py")
    monkeypatch.setattr(lite_change, "unverified", lambda *_a: True)
    assert hook.run("고침.")[0] == {"decision": "block", "reason": lite_change.BLOCK_REASON}


def test_one_setting_restores_blocking(hook: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(finish_modes.QUALITY_MODE_ENV, "block")
    monkeypatch.setattr(finish_hook, "ModelClaimVerifier", lambda **_k: _Judge(["근거 없는 문장"], []))
    result, outcome = hook.run(LONG)
    assert outcome == OUTCOME_BLOCK
    assert "원하시면" in result["reason"] and "근거 없는 문장" in result["reason"] and hook.jobs == []


def test_a_per_rule_mode_wins_over_the_quality_mode(hook: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(finish_modes.RULE_MODES_ENV, "offer=block")
    assert hook.run(OFFER)[1] == OUTCOME_BLOCK


@pytest.mark.parametrize("mode", ["block", "block_form"])
def test_inline_output_check_becomes_a_record(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.delenv(finish_modes.QUALITY_MODE_ENV, raising=False)
    monkeypatch.setenv("SCA_PLAN_OUTPUT_CHECK", mode)
    assert finish_hook._output_mode() == "record"
    monkeypatch.setenv(finish_modes.QUALITY_MODE_ENV, "block")
    assert finish_hook._output_mode() == mode


def test_detached_judge_records_findings_and_open_items(tmp_path: Path) -> None:
    job = tmp_path / "job.json"
    job.write_text(json.dumps({
        "state_dir": str(tmp_path), "session": "s1", "model": "sonnet", "answer": "답", "evidence": "",
        "verify": True, "ask_left": True, "ledger": True, "checks": [{"what": "건수", "how": ""}],
    }), encoding="utf-8")

    finish_hook._judge_observed_job(job, verifier=_Judge(["근거 없음"], ["남은 일"]), plan_judge=_PlanJudge())

    assert not job.exists()
    assert _logged(tmp_path) == {"verify", "left_model", "plan_check"}
    check = _rows(tmp_path, "finish-hook-plan-check.jsonl")[0]
    assert (check["blocked"], check["would_block"]) == (False, True)
    assert pending_ledger.read(tmp_path, "s1") == ("남은 일",)


def test_the_job_file_is_private(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    spawned: list[list[str]] = []
    monkeypatch.setattr("subprocess.Popen", lambda args, **_k: spawned.append(args))
    finish_hook._spawn_observed_judge(tmp_path, {"answer": "답"})
    path = Path(spawned[0][-1])
    assert spawned[0][-2] == "--judge-observed" and stat.S_IMODE(path.stat().st_mode) == 0o600


def test_codex_turn_records_without_a_rework_or_a_model_call() -> None:
    def forbidden(*_a: Any) -> Any:
        raise AssertionError("called")

    outcome = codex_finish_review.review_codex_turn(
        load_items=lambda: [{"type": "message"}], answer=OFFER, user_prompt="질문", env={"TURN_TIER": "owner"},
        rework=forbidden, verifier_factory=forbidden,
    )
    assert (outcome.verdict, outcome.answer) == (codex_finish_review.VERDICT_PASS, OFFER)
    assert "offer" in outcome.audit_fields()["finish_review"]["observed"]


def test_the_setting_reaches_the_hook_environment() -> None:
    built = ClaudeEnvironmentPolicy(profile_name="t").build({finish_modes.QUALITY_MODE_ENV: "block"})
    assert built.get(finish_modes.QUALITY_MODE_ENV) == "block"


def test_turn_without_edit_is_not_a_fix_claim_block() -> None:
    turn = Turn(answer="확인함.", tool_calls=(ToolCall("Read", {}, "x"),))
    assert fr.decide(turn, modes=finish_modes.resolve_rule_modes({})).action == "allow"


def test_a_block_records_the_rule_names(hook: Any, tmp_path: Path) -> None:
    hook.run(FIXED, EDIT)
    log = (tmp_path / "state" / "finish-hook-verify.jsonl").read_text(encoding="utf-8")
    records = [json.loads(line) for line in log.splitlines()]
    assert any("fix_unverified" in r.get("blocked_rules", []) for r in records)
