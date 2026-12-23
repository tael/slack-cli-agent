
from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.guard import finish_hook
from slack_cli_agent.guard import finish_review as fr
from slack_cli_agent.guard.finish_review import Finding

pytestmark = pytest.mark.usefixtures("quality_rules_block")

#: A finding another rule made, for tests where something else blocks too.
OTHER = Finding(name="offer", detail="다른 판정", guidance="다른 판정 안내")

ITEMS = ["요청 시각", "채널", "요청 요지", "소요 초", "성공 여부"]
GUESSES = [
    {"name": "고를 기준", "value": "처리 시간", "kind": "guess", "reason": "기준 미지정"},
    {"name": "대상 범위", "value": "실패 포함", "kind": "guess", "reason": "범위 미지정"},
]
GIVEN = {"name": "날짜", "value": "어제", "kind": "given", "reason": ""}
ASK = {"name": "대상", "value": "", "kind": "ask", "reason": "없음"}
ANSWER = "어제 최장 요청은 21:46 admin 채널의 '추천대로', 148.3초, 성공. 처리 시간 기준, 실패 포함"


def _plan(**over: Any) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "status": "ok", "intent": "최장 요청", "inputs": [GIVEN, *GUESSES], "ask": "", "ack": "x",
        "output": {"form": "한두줄", "items": ITEMS},
    }
    plan.update(over)
    return plan


def _verdict(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"missing_items": [], "unconfirmed_items": [], "extra": [], "undisclosed": []}
    base.update(over)
    return base


class TestSpec:
    def test_extracts_shape_item_and_estimate_from_a_v2_plan(self):
        spec = fr.plan_output_spec(_plan())
        assert spec == {"form": "한두줄", "items": ITEMS, "guesses": [
            {"name": "고를 기준", "value": "처리 시간"}, {"name": "대상 범위", "value": "실패 포함"},
        ]}

    @pytest.mark.parametrize("plan", [
        {"status": "ok", "checks": [{"what": "a", "how": "b"}]},
        _plan(status="pending"),
        _plan(status="failed"),
        _plan(inputs=[GIVEN, ASK]),
        _plan(output={"form": "없는형태", "items": ["a"]}),
        None,
        "x",
    ])
    def test_plan_to_skip_is_none(self, plan):
        assert fr.plan_output_spec(plan) is None

    def test_switch_value(self):
        assert fr.plan_output_mode({}) == ""
        assert fr.plan_output_mode({fr.PLAN_OUTPUT_CHECK_ENV: "record"}) == "record"
        assert fr.plan_output_mode({fr.PLAN_OUTPUT_CHECK_ENV: " block "}) == "block"
        assert fr.plan_output_mode({fr.PLAN_OUTPUT_CHECK_ENV: "1"}) == ""


class TestForm:
    def test_one_line_answer_passes(self):
        assert fr.form_violation("한두줄", ANSWER) is None

    def test_one_or_two_line_violation_if_bullet_lines_present(self):
        answer = ANSWER + "\n- 시간 분해\n- 2위\n- 총 61건"
        assert fr.form_violation("한두줄", answer) == "한두줄"

    def test_a_numbered_line_and_three_lines_are_also_a_violation(self):
        assert fr.form_violation("한두줄", "a\n1. b") == "한두줄"
        assert fr.form_violation("한두줄", "a\nb\nc") == "한두줄"

    def test_the_response_end_marker_and_watch_line_are_not_counted(self):
        assert fr.form_violation("한두줄", ANSWER + "\n둘째 줄\n[[NOWATCH]]") is None
        assert fr.form_violation("한두줄", ANSWER + "\n둘째 줄\n[[WATCH: 내일 확인]]") is None

    def test_two_or_more_choices_is_exempt(self):
        answer = "질문 : 지금 상태는?\n1. 충전 중\n2. 분리함\n3. 꺼짐\n추천 : 1~3 중 선택"
        assert fr.form_violation("한두줄", answer) is None
        assert fr.form_violation("문단", answer) is None

    def test_a_single_choice_is_not_exempt(self):
        assert fr.form_violation("한두줄", "질문 : 지금 상태는?\n1. 충전 중") == "한두줄"

    def test_a_paragraph_blocks_only_bullets(self):
        assert fr.form_violation("문단", "가나다\n라마바") is None
        assert fr.form_violation("문단", "가나다\n* 라마바") == "문단"

    def test_a_list_table_or_long_text_is_not_seen_as_code(self):
        assert fr.form_violation("목록", "a\nb\nc\nd") is None
        assert fr.form_violation("표", "- a") is None


def _output(verdict: dict[str, Any]) -> str:
    return json.dumps({"type": "result", "structured_output": verdict}, ensure_ascii=False)


def _runner(stdout: str = "", exc: Exception | None = None):
    calls: list[dict[str, Any]] = []

    def run(cmd, **kwargs):
        calls.append({"cmd": cmd, **kwargs})
        if exc is not None:
            raise exc
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    run.calls = calls  # type: ignore[attr-defined]
    return run


def _judge(runner, env=None) -> fr.OutputCheckJudge:
    return fr.OutputCheckJudge(runner=runner, executable="claude", env=env or {})


def _spec(plan: dict[str, Any] | None = None) -> dict[str, Any]:
    spec = fr.plan_output_spec(plan or _plan())
    assert spec is not None
    return spec


class TestJudgePrompt:
    def test_unconfirmed_is_only_the_value_not_looked_up(self):
        assert "조회하지 않았다고 적은 것" in fr._OUTPUT_CHECK_PROMPT
        assert "닿을 수 없는 이유를 적은 것은 넣지 않는다" in fr._OUTPUT_CHECK_PROMPT


class TestJudge:
    def test_input_is_shape_item_estimate_answer_and_no_tool_grounds(self):
        runner = _runner(_output(_verdict()))
        judge = _judge(runner)
        verdict = judge(_spec(), ANSWER)
        assert judge.status == "ok" and verdict == _verdict()
        call = runner.calls[0]
        assert call["cmd"][:4] == ["claude", "-p", "--model", "haiku"] and "--json-schema" in call["cmd"]
        assert call["env"][fr.VERIFY_NESTED_ENV] == "1"
        for needle in ("한두줄", "요청 시각", "성공 여부", "고를 기준", "처리 시간", ANSWER):
            assert needle in call["input"]
        assert "[근거]" not in call["input"]

    def test_extra_up_to_three_only(self):
        runner = _runner(_output(_verdict(extra=["a", "b", "c", "d"])))
        verdict = _judge(runner)(_spec(), ANSWER)
        assert verdict is not None and verdict["extra"] == ["a", "b", "c"]
        cmd = runner.calls[0]["cmd"]
        schema = json.loads(cmd[cmd.index("--json-schema") + 1])
        assert schema["properties"]["extra"]["maxItems"] == 3
        assert set(schema["required"]) == {"missing_items", "unconfirmed_items", "extra", "undisclosed"}

    def test_no_estimate_leaves_undisclosed_blank(self):
        runner = _runner(_output(_verdict(undisclosed=["x"])))
        verdict = _judge(runner)(_spec(_plan(inputs=[GIVEN])), ANSWER)
        assert verdict is not None and verdict["undisclosed"] == []

    def test_failure_is_none_and_state(self):
        judge = _judge(_runner(exc=subprocess.TimeoutExpired("c", 1)))
        assert judge(_spec(), ANSWER) is None and judge.status == "error:TimeoutExpired"
        judge = _judge(_runner("not json"))
        assert judge(_spec(), ANSWER) is None and judge.status == "error:no_json"
        judge = _judge(_runner(_output({"missing_items": "x"})))
        assert judge(_spec(), ANSWER) is None and judge.status == "error:bad_json"

    def test_a_nested_call_is_skipped(self):
        runner = _runner(_output(_verdict()))
        judge = _judge(runner, env={fr.VERIFY_NESTED_ENV: "1"})
        assert judge(_spec(), ANSWER) is None
        assert judge.status == "skip_nested" and not runner.calls


class TestOutcome:
    def test_when_all_match_there_is_no_block(self):
        assert fr.plan_output_outcome(_verdict(), None, "한두줄", block_count=0, cap=1).reason is None

    def test_all_reason_phrases(self):
        verdict = _verdict(
            missing_items=["소요 초"], unconfirmed_items=["채널"], extra=["2위", "총 건수"], undisclosed=["처리 시간"],
        )
        reason = fr.plan_output_outcome(verdict, "한두줄", "한두줄", block_count=0, cap=1).reason
        assert reason is not None
        assert "소요 초" not in reason and "2위" not in reason
        for part in (
            "미확인으로 남긴 항목은 도구로 찾아 채운다: 채널",
            "형태는 한두줄 이다",
            fr.OUTPUT_TAIL_NOTE,
        ):
            assert part in reason

    def test_does_not_include_lines_that_do_not_apply(self):
        reason = fr.plan_output_outcome(_verdict(unconfirmed_items=["a"]), None, "표", block_count=0, cap=1).reason
        assert reason is not None and "형태는" not in reason and "추정한" not in reason

    def test_missing_items_and_additions_are_only_recorded_not_blocked(self):
        verdict = _verdict(missing_items=["습도"], extra=["2위"])
        assert fr.plan_output_outcome(verdict, None, "표", block_count=0, cap=1).reason is None

    def test_blocks_on_shape_mismatch_alone_regardless_of_judge_failure(self):
        reason = fr.plan_output_outcome(None, "문단", "문단", block_count=0, cap=1).reason
        assert reason is not None and "형태는 문단 이다" in reason

    def test_judge_failure_with_shape_pass_means_no_block(self):
        assert fr.plan_output_outcome(None, None, "문단", block_count=0, cap=1).reason is None

    def test_does_not_block_if_upper_bound_exceeded(self):
        bad = _verdict(unconfirmed_items=["a"])
        assert fr.plan_output_outcome(bad, None, "표", block_count=1, cap=1).reason is None
        assert fr.plan_output_outcome(bad, None, "표", block_count=1, cap=2).reason is not None

    def test_estimated_nondisclosure_is_only_recorded_not_blocked(self):
        verdict = _verdict(undisclosed=["처리 시간"])
        assert fr.plan_output_outcome(verdict, None, "표", block_count=0, cap=1).reason is None


class _FakeJudge:
    def __init__(self, verdict):
        self.verdict, self.status, self.elapsed, self.calls = verdict, "ok", 0.1, 0

    def __call__(self, spec, answer):
        self.calls += 1
        self.answer = answer
        return self.verdict


def _write_transcript(tmp_path: Path, plan: Any, answer: str = ANSWER, injected: bool = False) -> Path:
    path = tmp_path / "t.jsonl"
    rows = [
        {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "어제 가장 오래 걸린 요청"}},
        {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [
            {"type": "text", "text": answer}]}},
    ]
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    Path(str(path) + ".plan.json").write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    if injected:
        Path(str(path) + ".plan.injected").write_text("1", encoding="utf-8")
    return path


def _run_hook(monkeypatch, tmp_path, judge, *, mode="block", plan=None, decision="allow", cap=None,
              transcript=None, injected=False, answer=ANSWER):
    transcript = transcript or _write_transcript(tmp_path, plan or _plan(), answer, injected)
    for name in (fr.PLAN_OUTPUT_CHECK_ENV, fr.PLAN_CHECK_MAX_BLOCKS_ENV, fr.PLAN_CHECK_ENV):
        monkeypatch.delenv(name, raising=False)
    if mode:
        monkeypatch.setenv(fr.PLAN_OUTPUT_CHECK_ENV, mode)
    if cap:
        monkeypatch.setenv(fr.PLAN_CHECK_MAX_BLOCKS_ENV, str(cap))
    monkeypatch.setenv("SCA_FINISH_VERIFY", "0")
    monkeypatch.setenv("FINISH_HOOK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(finish_hook, "review", lambda *a, **k: [OTHER] if decision == "block" else [])
    monkeypatch.setattr(finish_hook, "_make_output_check_judge", lambda model: judge)
    spawned: list[Path] = []
    monkeypatch.setattr(finish_hook, "_spawn_output_judge", lambda job: spawned.append(job))
    payload = {"session_id": "s", "transcript_path": str(transcript), "last_assistant_message": answer}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    finish_hook.main(["x"])
    text = out.getvalue().strip()
    return (json.loads(text) if text else {}), Path(str(transcript) + ".plan.output.json"), spawned


BAD = _verdict(unconfirmed_items=["채널"])


class TestBlockMode:
    def test_blocks_once_and_records_on_mismatch(self, monkeypatch, tmp_path):
        judge = _FakeJudge(BAD)
        out, record_file, spawned = _run_hook(monkeypatch, tmp_path, judge, injected=True)
        assert out["decision"] == "block" and "미확인으로 남긴 항목은 도구로 찾아 채운다: 채널" in out["reason"]
        record = json.loads(record_file.read_text(encoding="utf-8"))
        assert record["blocked"] is True and record["injected"] is True and record["mode"] == "block"
        assert record["verdict"] == BAD and record["round"] == 1 and not spawned

    def test_passes_and_keeps_record_when_matches(self, monkeypatch, tmp_path):
        out, record_file, _ = _run_hook(monkeypatch, tmp_path, _FakeJudge(_verdict()))
        record = json.loads(record_file.read_text(encoding="utf-8"))
        assert out == {} and record["blocked"] is False and record["injected"] is False

    def test_blocks_a_response_that_violates_the_shape_even_if_the_judge_passes(self, monkeypatch, tmp_path):
        out, _, _ = _run_hook(monkeypatch, tmp_path, _FakeJudge(_verdict()), answer=ANSWER + "\n- a\n- b")
        assert out["decision"] == "block" and "형태는 한두줄 이다" in out["reason"]

    def test_recheck_after_block_does_not_block_again(self, monkeypatch, tmp_path):
        transcript = _write_transcript(tmp_path, _plan())
        _run_hook(monkeypatch, tmp_path, _FakeJudge(BAD), transcript=transcript)
        out, record_file, _ = _run_hook(monkeypatch, tmp_path, _FakeJudge(BAD), transcript=transcript)
        assert out == {} and json.loads(record_file.read_text(encoding="utf-8"))["round"] == 2

    def test_upper_bound_follows_environment_variable(self, monkeypatch, tmp_path):
        transcript = _write_transcript(tmp_path, _plan())
        _run_hook(monkeypatch, tmp_path, _FakeJudge(BAD), transcript=transcript, cap=2)
        out, _, _ = _run_hook(monkeypatch, tmp_path, _FakeJudge(BAD), transcript=transcript, cap=2)
        assert out["decision"] == "block"

    def test_judge_failure_does_not_block(self, monkeypatch, tmp_path):
        judge = _FakeJudge(None)
        judge.status = "error:TimeoutExpired"
        out, record_file, _ = _run_hook(monkeypatch, tmp_path, judge)
        record = json.loads(record_file.read_text(encoding="utf-8"))
        assert out == {} and record["status"] == "error:TimeoutExpired"

    def test_judge_does_not_look_at_the_reply_end_marker(self, monkeypatch, tmp_path):
        # The judge flagged [[RECIPIENT:ASKER]] as extra content.
        judge = _FakeJudge(_verdict())
        _run_hook(monkeypatch, tmp_path, judge, answer=ANSWER + "\n[[RECIPIENT:ASKER]]")
        assert "RECIPIENT" not in judge.answer and judge.answer.startswith("어제 최장")

    def test_a_log_line_is_left(self, monkeypatch, tmp_path):
        _run_hook(monkeypatch, tmp_path, _FakeJudge(BAD))
        lines = (tmp_path / "state" / "finish-hook-plan-output.jsonl").read_text(encoding="utf-8").splitlines()
        assert json.loads(lines[0])["blocked"] is True


class TestSkips:
    def test_when_off_it_does_not_call(self, monkeypatch, tmp_path):
        judge = _FakeJudge(BAD)
        out, record_file, spawned = _run_hook(monkeypatch, tmp_path, judge, mode="")
        assert out == {} and judge.calls == 0 and not record_file.exists() and not spawned

    @pytest.mark.parametrize("plan", [
        {"status": "ok", "checks": [{"what": "a", "how": "b"}]},
        _plan(status="pending"),
        _plan(inputs=[GIVEN, ASK]),
    ])
    def test_v1_ask_pending_plan_is_skipped(self, monkeypatch, tmp_path, plan):
        judge = _FakeJudge(BAD)
        out, record_file, spawned = _run_hook(monkeypatch, tmp_path, judge, plan=plan)
        assert out == {} and judge.calls == 0 and not record_file.exists() and not spawned

    def test_even_if_another_block_exists_it_judges_together_and_guides_once(self, monkeypatch, tmp_path):
        judge = _FakeJudge(BAD)
        out, record_file, _ = _run_hook(monkeypatch, tmp_path, judge, decision="block")
        assert judge.calls == 1 and record_file.exists()
        assert "다른 판정 안내" in out["reason"] and "미확인으로 남긴 항목" in out["reason"]


class TestRecordMode:
    def test_starts_separate_process_with_no_inline_verdict_or_block(self, monkeypatch, tmp_path):
        judge = _FakeJudge(BAD)
        out, _, spawned = _run_hook(monkeypatch, tmp_path, judge, mode="record", injected=True)
        assert out == {} and judge.calls == 0 and len(spawned) == 1
        job = json.loads(spawned[0].read_text(encoding="utf-8"))
        assert job["injected"] is True and job["answer"] == ANSWER and job["spec"]["form"] == "한두줄"
        assert job["transcript"].endswith("t.jsonl")

    def test_worker_that_received_job_file_records(self, monkeypatch, tmp_path):
        _, _, spawned = _run_hook(monkeypatch, tmp_path, _FakeJudge(BAD), mode="record")
        worker_judge = _FakeJudge(BAD)
        monkeypatch.setattr(finish_hook, "_make_output_check_judge", lambda model: worker_judge)
        assert finish_hook.main(["finish_hook.py", "--judge-output", str(spawned[0])]) == 0
        record_file = Path(str(tmp_path / "t.jsonl") + ".plan.output.json")
        record = json.loads(record_file.read_text(encoding="utf-8"))
        assert record["mode"] == "record" and record["would_block"] is True and record["blocked"] is False
        assert record["verdict"] == BAD and worker_judge.calls == 1
        assert not spawned[0].exists()
        log = tmp_path / "state" / "finish-hook-plan-output.jsonl"
        assert json.loads(log.read_text(encoding="utf-8").splitlines()[0])["mode"] == "record"

    def test_record_mode_does_not_display_even_with_other_blocks(self, monkeypatch, tmp_path):
        _, _, spawned = _run_hook(monkeypatch, tmp_path, _FakeJudge(BAD), mode="record", decision="block")
        assert not spawned


class TestFormBlockMode:
    def test_one_or_two_line_violation_is_blocked_without_judge_and_verdict_is_separated(self, monkeypatch, tmp_path):
        judge = _FakeJudge(_verdict())
        out, _, spawned = _run_hook(monkeypatch, tmp_path, judge, mode="block_form", answer=ANSWER + "\n- a\n- b")
        assert out["decision"] == "block" and "형태는 한두줄 이다" in out["reason"]
        assert judge.calls == 0 and len(spawned) == 1
        log = (tmp_path / "state" / "finish-hook-plan-output.jsonl").read_text(encoding="utf-8").splitlines()
        assert json.loads(log[-1])["status"] == "form_block"

    def test_keeping_the_shape_separates_only_the_verdict_without_blocking(self, monkeypatch, tmp_path):
        judge = _FakeJudge(BAD)
        out, _, spawned = _run_hook(monkeypatch, tmp_path, judge, mode="block_form")
        assert out == {} and judge.calls == 0 and len(spawned) == 1

    def test_a_paragraph_is_not_blocked_even_with_bullets(self, monkeypatch, tmp_path):
        plan = _plan(output={"form": "문단", "items": ITEMS})
        out, _, spawned = _run_hook(monkeypatch, tmp_path, _FakeJudge(_verdict()), mode="block_form", plan=plan,
                                    answer=ANSWER + "\n- a")
        assert out == {} and len(spawned) == 1

    def test_recheck_after_block_does_not_block_again(self, monkeypatch, tmp_path):
        transcript = _write_transcript(tmp_path, _plan(), ANSWER + "\n- a\n- b")
        _run_hook(monkeypatch, tmp_path, _FakeJudge(_verdict()), mode="block_form", transcript=transcript,
                  answer=ANSWER + "\n- a\n- b")
        out, _, _ = _run_hook(monkeypatch, tmp_path, _FakeJudge(_verdict()), mode="block_form",
                              transcript=transcript, answer=ANSWER + "\n- a\n- b")
        assert out == {}

    def test_skips_if_another_block_exists(self, monkeypatch, tmp_path):
        _, _, spawned = _run_hook(monkeypatch, tmp_path, _FakeJudge(_verdict()), mode="block_form",
                                  decision="block", answer=ANSWER + "\n- a\n- b")
        assert not spawned


class TestWiring:
    def test_config_default_is_off(self):
        assert RuntimeSettings().plan_output_check == ""

    def test_engine_environment_allowlist(self):
        assert fr.PLAN_OUTPUT_CHECK_ENV in ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS

    @pytest.mark.parametrize(("intake", "value", "expected"), [
        (True, "record", "record"), (True, "block", "block"), (True, "block_form", "block_form"),
        (True, "", None),
        (True, "bogus", None), (False, "block", None),
    ])
    def test_environment_loads_only_record_block_when_with_intake(self, tmp_path, intake, value, expected):
        from planner_reply import plan_env
        from test_pipeline import build_pipeline, ok_response

        pipeline, _ = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline._plan_gate_responses = 3
        pipeline._plan_intake = intake
        pipeline._plan_output_check = value
        assert plan_env(pipeline).get(fr.PLAN_OUTPUT_CHECK_ENV) == expected
