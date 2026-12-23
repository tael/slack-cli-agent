
from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from planner_reply import plan_env
from test_pipeline import build_pipeline, ok_response

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.guard import finish_hook
from slack_cli_agent.guard import finish_review as fr
from slack_cli_agent.guard.finish_review import Finding

pytestmark = pytest.mark.usefixtures("quality_rules_block")

#: A finding another rule made, for tests where something else blocks too.
OTHER = Finding(name="offer", detail="다른 판정", guidance="다른 판정 안내")

CHECKS = [
    {"what": "배포 로그에 오류가 없다", "how": "로그 조회"},
    {"what": "건수가 12건이다", "how": "DB 조회"},
]


def _judge_output(results: list[dict[str, Any]]) -> str:
    return json.dumps({"type": "result", "structured_output": {"results": results}}, ensure_ascii=False)


def _runner(stdout: str = "", exc: Exception | None = None):
    calls: list[dict[str, Any]] = []

    def run(cmd, **kwargs):
        calls.append({"cmd": cmd, **kwargs})
        if exc is not None:
            raise exc
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    run.calls = calls  # type: ignore[attr-defined]
    return run


def _judge(runner, env=None) -> fr.PlanCheckJudge:
    return fr.PlanCheckJudge(runner=runner, executable="claude", env=env or {})


def _verdict(what: str, verdict: str, marked: bool = False) -> dict[str, Any]:
    return {"what": what, "verdict": verdict, "basis": "근거", "marked_unconfirmed": marked}


class TestJudge:
    def test_checks_a_short_answer_too(self):
        runner = _runner(_judge_output([_verdict(CHECKS[0]["what"], "충족")]))
        judge = _judge(runner)
        results = judge(CHECKS[:1], "네", "로그 정상")
        assert judge.status == "ok" and results and results[0]["verdict"] == "충족"
        call = runner.calls[0]
        assert call["cmd"][:4] == ["claude", "-p", "--model", "sonnet"]
        assert "--tools" in call["cmd"] and "--json-schema" in call["cmd"]
        assert call["env"][fr.VERIFY_NESTED_ENV] == "1"
        assert "배포 로그에 오류가 없다" in call["input"] and "로그 정상" in call["input"]

    def test_reads_last_result_from_event_array_output(self):
        """claude -p --output-format json 2.1.325 emits an event array, not an object."""
        events = [
            {"type": "system", "subtype": "init", "tools": []},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "{x}"}]}},
            json.loads(_judge_output([_verdict(CHECKS[0]["what"], "미충족")])),
        ]
        judge = _judge(_runner(json.dumps(events, ensure_ascii=False)))
        results = judge(CHECKS[:1], "네", "로그 정상")
        assert judge.status == "ok" and results and results[0]["verdict"] == "미충족"

    def test_array_without_result_is_bad_json(self):
        judge = _judge(_runner(json.dumps([{"type": "system"}])))
        assert judge(CHECKS, "a", "b") is None
        assert judge.status == "error:bad_json"

    def test_answer_asking_user_back_about_missing_item_instructs_to_treat_that_item_baseline_as_met(self):
        """A reply asking which item is meant must count that item's check as satisfied."""
        runner = _runner(_judge_output([]))
        _judge(runner)(CHECKS[:1], "무엇을 다시 확인할까요?", "")
        prompt = runner.calls[0]["input"]
        assert "되묻는 답" in prompt and "충족" in prompt.split("되묻는 답")[1].split("\n")[0]
        assert "추정으로 진행" in prompt

    def test_it_does_not_run_in_a_nested_call(self):
        runner = _runner(_judge_output([]))
        judge = _judge(runner, env={fr.VERIFY_NESTED_ENV: "1"})
        assert judge(CHECKS, "a", "b") is None
        assert judge.status == "skip_nested" and not runner.calls

    @pytest.mark.parametrize(
        ("stdout", "exc", "status"),
        [
            ("", subprocess.TimeoutExpired("claude", 90), "error:TimeoutExpired"),
            ("모름", None, "error:no_json"),
            (json.dumps({"type": "result", "structured_output": {"x": 1}}), None, "error:bad_json"),
        ],
    )
    def test_failure_is_none_and_state(self, stdout, exc, status):
        judge = _judge(_runner(stdout, exc))
        assert judge(CHECKS, "a", "b") is None
        assert judge.status == status

    def test_the_verification_model_designation_follows_the_verification_model_config(self):
        runner = _runner(_judge_output([]))
        fr.PlanCheckJudge(model="haiku", runner=runner, executable="claude", env={})(CHECKS, "a", "b")
        assert runner.calls[0]["cmd"][3] == "haiku"


class TestOutcome:
    def test_an_unmet_condition_blocks_and_states_the_baseline(self):
        results = [_verdict("A", "미충족"), _verdict("B", "충족")]
        out = fr.plan_check_outcome(results, prior_keys=frozenset(), block_count=0, cap=1)
        assert out.reason and "A" in out.reason and "B" not in out.reason
        assert out.keys == {"A"}

    def test_unverifiable_blocks_without_a_display_mark(self):
        out = fr.plan_check_outcome([_verdict("C", "확인불가")], prior_keys=frozenset(), block_count=0, cap=1)
        assert out.reason and "미확인" in out.reason

    def test_unverifiable_passes_if_the_answer_already_displayed_it(self):
        out = fr.plan_check_outcome(
            [_verdict("C", "확인불가", marked=True)], prior_keys=frozenset(), block_count=0, cap=1,
        )
        assert out.reason is None

    def test_does_not_block_if_upper_bound_used(self):
        out = fr.plan_check_outcome([_verdict("A", "미충족")], prior_keys=frozenset(), block_count=1, cap=1)
        assert out.reason is None

    def test_does_not_block_again_baseline_already_blocked(self):
        out = fr.plan_check_outcome([_verdict("A", "미충족")], prior_keys=frozenset({"A"}), block_count=1, cap=2)
        assert out.reason is None

    def test_when_all_are_satisfied_it_passes(self):
        out = fr.plan_check_outcome([_verdict("A", "충족")], prior_keys=frozenset(), block_count=0, cap=1)
        assert out.reason is None

    def test_upper_bound_environment_variable(self):
        assert "plan_check" not in fr.resolve_rule_caps({})
        assert fr.RULE_SPECS["plan_check"].max_blocks == 1
        assert fr.resolve_rule_caps({fr.PLAN_CHECK_MAX_BLOCKS_ENV: "2"})["plan_check"] == 2
        assert "plan_check" not in fr.resolve_rule_caps({fr.PLAN_CHECK_MAX_BLOCKS_ENV: "x"})

    def test_switch(self):
        assert not fr.plan_check_enabled({})
        assert not fr.plan_check_enabled({fr.PLAN_CHECK_ENV: "0"})
        assert fr.plan_check_enabled({fr.PLAN_CHECK_ENV: "1"})


ANSWER = "네, 끝났습니다."


def _write_transcript(tmp_path: Path, checks: list | None = None) -> Path:
    checks = CHECKS if checks is None else checks
    path = tmp_path / "t.jsonl"
    rows = [
        {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "배포하고 확인해줘"}},
        {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "tail log"}}]}},
        {"type": "user", "uuid": "u2", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "오류 없음"}]}},
        {"type": "assistant", "uuid": "a2", "message": {"role": "assistant", "content": [
            {"type": "text", "text": ANSWER}]}},
    ]
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    Path(str(path) + ".plan.json").write_text(
        json.dumps({"status": "ok", "type": "short", "checks": checks}, ensure_ascii=False), encoding="utf-8",
    )
    return path


class _FakeJudge:
    def __init__(self, results):
        self.results, self.status, self.elapsed, self.calls = results, "ok", 0.1, 0

    def __call__(self, checks, answer, evidence):
        self.calls += 1
        return self.results


def _run_hook(monkeypatch, tmp_path, judge, *, on=True, decision="allow", cap=None, transcript=None):
    transcript = transcript or _write_transcript(tmp_path)
    for name in (fr.PLAN_CHECK_ENV, fr.PLAN_CHECK_MAX_BLOCKS_ENV):
        monkeypatch.delenv(name, raising=False)
    if on:
        monkeypatch.setenv(fr.PLAN_CHECK_ENV, "1")
    if cap:
        monkeypatch.setenv(fr.PLAN_CHECK_MAX_BLOCKS_ENV, str(cap))
    monkeypatch.setenv("SCA_FINISH_VERIFY", "0")
    monkeypatch.setenv("FINISH_HOOK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(finish_hook, "review", lambda *a, **k: [OTHER] if decision == "block" else [])
    monkeypatch.setattr(finish_hook, "_make_plan_check_judge", lambda model: judge)
    payload = {"session_id": "s", "transcript_path": str(transcript), "last_assistant_message": ANSWER}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    finish_hook.main(["x"])
    text = out.getvalue().strip()
    return (json.loads(text) if text else {}), Path(str(transcript) + ".plan.checks.json")


UNMET = [_verdict("배포 로그에 오류가 없다", "충족"), _verdict("건수가 12건이다", "미충족")]


class TestHook:
    def test_when_off_it_does_not_call_the_judge_and_output_is_the_same(self, monkeypatch, tmp_path):
        judge = _FakeJudge(UNMET)
        out, checks_file = _run_hook(monkeypatch, tmp_path, judge, on=False)
        assert out == {} and judge.calls == 0 and not checks_file.exists()

    def test_an_unmet_condition_blocks_once_and_records(self, monkeypatch, tmp_path):
        judge = _FakeJudge(UNMET)
        out, checks_file = _run_hook(monkeypatch, tmp_path, judge)
        assert out["decision"] == "block" and "건수가 12건이다" in out["reason"]
        record = json.loads(checks_file.read_text(encoding="utf-8"))
        assert record["blocked"] is True and record["round"] == 1
        assert [r["verdict"] for r in record["results"]] == ["충족", "미충족"]

    def test_recheck_after_block_is_recorded_but_does_not_block_again(self, monkeypatch, tmp_path):
        transcript = _write_transcript(tmp_path)
        _run_hook(monkeypatch, tmp_path, _FakeJudge(UNMET), transcript=transcript)
        judge = _FakeJudge([_verdict("건수가 12건이다", "미충족")])
        out, checks_file = _run_hook(monkeypatch, tmp_path, judge, transcript=transcript)
        assert out == {} and judge.calls == 1
        record = json.loads(checks_file.read_text(encoding="utf-8"))
        assert record["blocked"] is False and record["round"] == 2

    def test_even_if_another_check_blocks_it_judges_together_and_guides_once(self, monkeypatch, tmp_path):
        judge = _FakeJudge(UNMET)
        out, checks_file = _run_hook(monkeypatch, tmp_path, judge, decision="block")
        assert judge.calls == 1 and checks_file.exists()
        assert "다른 판정 안내" in out["reason"] and "건수가 12건이다" in out["reason"]

    def test_skipped_without_checks(self, monkeypatch, tmp_path):
        judge = _FakeJudge(UNMET)
        transcript = _write_transcript(tmp_path, checks=[{"what": "", "how": ""}])
        out, _ = _run_hook(monkeypatch, tmp_path, judge, transcript=transcript)
        assert out == {} and judge.calls == 0

    def test_verdict_failure_does_not_block_and_leaves_state(self, monkeypatch, tmp_path):
        judge = _FakeJudge(None)
        judge.status = "error:TimeoutExpired"
        out, checks_file = _run_hook(monkeypatch, tmp_path, judge)
        assert out == {}
        record = json.loads(checks_file.read_text(encoding="utf-8"))
        assert record["blocked"] is False and record["status"] == "error:TimeoutExpired"

    def test_upper_bound_counts_per_rule_and_filters_duplicates_by_baseline_phrase(self, monkeypatch, tmp_path):
        transcript = _write_transcript(tmp_path)
        _run_hook(monkeypatch, tmp_path, _FakeJudge(UNMET), transcript=transcript, cap=2)
        again, _ = _run_hook(monkeypatch, tmp_path, _FakeJudge(UNMET), transcript=transcript, cap=2)
        assert again == {}
        out, _ = _run_hook(
            monkeypatch, tmp_path, _FakeJudge([_verdict("새 기준", "미충족")]), transcript=transcript, cap=2,
        )
        assert out["decision"] == "block" and "새 기준" in out["reason"]


class TestWiring:
    def test_config_default_is_off(self):
        assert RuntimeSettings().plan_intake_check is False

    def test_engine_environment_allowlist(self):
        allowed = ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS
        assert fr.PLAN_CHECK_ENV in allowed and fr.PLAN_CHECK_MAX_BLOCKS_ENV in allowed

    def test_environment_loads_only_when_with_intake(self, tmp_path):
        for intake, check, expected in [(True, True, "1"), (False, True, None), (True, False, None)]:
            pipeline, _ = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
            pipeline._plan_gate_responses = 3
            pipeline._plan_intake = intake
            pipeline._plan_intake_check = check
            assert plan_env(pipeline).get(fr.PLAN_CHECK_ENV) == expected
