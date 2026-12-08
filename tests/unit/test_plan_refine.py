
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest
from test_pipeline import build_pipeline
from test_plan_intake import BASE_SHA, BRANCH_PLAN, INTAKE, _sha

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.engine.tool_selection import ToolSelection
from slack_cli_agent.guard import plan_start as ps

REFINE_OK: dict[str, Any] = {
    "refined": "2026-11-18 21시대 신지 응답 지연 3건의 원인을 확인해줘",
    "resolved": [{"from": "어제", "to": "2026-11-18", "basis": "현재 시각 2026-11-19"}],
    "unresolved": ["3시가 오전인지 오후인지"],
}
NOW = datetime(2026, 11, 18, 16, 40, tzinfo=UTC)


def _cli(plan: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    out = json.dumps({"is_error": False, "structured_output": plan, "total_cost_usd": 0.001})
    return subprocess.CompletedProcess([], 0, out, "")


class Calls:
    def __init__(self, plan: dict[str, Any] | None = None, refine: Any = None) -> None:
        self.plan = plan or {"type": "short", "branches": []}
        self.refine = refine
        self.planner_prompts: list[str] = []
        self.refine_prompts: list[str] = []

    def planner(self, prompt: str, model: str, timeout: float) -> subprocess.CompletedProcess[str]:
        self.planner_prompts.append(prompt)
        return _cli(self.plan)

    def refiner(self, prompt: str, model: str, timeout: float) -> subprocess.CompletedProcess[str]:
        self.refine_prompts.append(prompt)
        if isinstance(self.refine, Exception):
            raise self.refine
        return self.refine if isinstance(self.refine, subprocess.CompletedProcess) else _cli(self.refine)


def _run(tmp_path: Path, calls: Calls, request: str = "그거 왜 그래?", context: str = "") -> dict[str, Any]:
    transcript = str(tmp_path / "s.jsonl")
    ps.prompt_path(transcript).write_text(request, encoding="utf-8")
    if context:
        ps.context_path(transcript).write_text(context, encoding="utf-8")
    return ps.run(transcript, caller=calls.planner, refiner=calls.refiner, now=NOW)


class TestSwitchOffIsUnchanged:
    @pytest.mark.parametrize("delegation", [False, True])
    def test_when_off_guideline_and_schema_equal_the_pre_change_bytes(self, delegation: bool) -> None:
        prompt_sha, schema_sha = BASE_SHA[delegation]
        assert _sha(ps.planner_prompt(delegation, None, False, None, "")) == prompt_sha
        assert _sha(json.dumps(ps.schema(delegation, None, False, ""), sort_keys=True)) == schema_sha

    def test_when_off_there_is_no_refine_call_or_record(self, tmp_path: Path) -> None:
        calls = Calls(refine=REFINE_OK)
        record = _run(tmp_path, calls, "요청 원문")
        assert calls.refine_prompts == [] and calls.planner_prompts == ["요청 원문"]
        assert "refine" not in record and record["status"] == "ok"

    def test_unknown_value_means_off(self) -> None:
        for raw in ("", " ", "0", "on", "Separate1"):
            assert ps.refine_mode({ps.REFINE_ENV: raw}) == ""
        assert ps.refine_mode({}) == ""
        assert ps.refine_mode({ps.REFINE_ENV: " separate "}) == "separate"
        assert ps.refine_mode({ps.REFINE_ENV: "combined"}) == "combined"

    def test_the_previous_conversation_is_written_to_the_file_beside_the_plan_only_when_refinement_is_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        transcript = str(tmp_path / "t.jsonl")
        Path(transcript).write_text(
            json.dumps({"type": "user", "message": {"content": "앞 질문"}}) + "\n", encoding="utf-8"
        )
        monkeypatch.setenv(ps.PLAN_GATE_ENV, "3")
        ps.start({"transcript_path": transcript, "prompt": "후속"}, spawn=lambda *a, **k: None)
        assert not ps.context_path(transcript).exists()
        monkeypatch.setenv(ps.REFINE_ENV, "separate")
        ps.start({"transcript_path": transcript, "prompt": "후속"}, spawn=lambda *a, **k: None)
        assert "앞 질문" in ps.context_path(transcript).read_text(encoding="utf-8")


class TestSeparate:
    def test_the_refinement_result_enters_the_plan_input_and_is_recorded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(ps.REFINE_ENV, "separate")
        calls = Calls(refine=REFINE_OK)
        record = _run(tmp_path, calls, "그거 왜 그래?", context="사용자: 어제 늦던데")
        prompt = calls.planner_prompts[0]
        assert REFINE_OK["refined"] in prompt
        assert "어제 → 2026-11-18" in prompt and "3시가 오전인지 오후인지" in prompt
        assert "그거 왜 그래?" in prompt
        refine = record["refine"]
        assert refine["mode"] == "separate" and refine["status"] == "ok"
        assert refine["refined"] == REFINE_OK["refined"] and refine["resolved"] == REFINE_OK["resolved"]
        assert refine["unresolved"] == REFINE_OK["unresolved"] and isinstance(refine["elapsed_sec"], float)
        assert record["status"] == "ok"

    def test_the_refinement_input_has_the_current_kst_clock_time_the_previous_conversation_and_the_request(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(ps.REFINE_ENV, "separate")
        calls = Calls(refine=REFINE_OK)
        _run(tmp_path, calls, "그거 왜 그래?", context="사용자: 어제 늦던데")
        text = calls.refine_prompts[0]
        assert "2026-11-19 (목) 01:40 KST" in text
        assert "사용자: 어제 늦던데" in text and text.rstrip().endswith("그거 왜 그래?")

    def test_refinement_guideline_prohibits_groundless_guessing_target_rewording_and_scope_change(self) -> None:
        text = ps.refine_prompt()
        assert "basis" in text and "추측" in text
        assert "대상어" in text and "치과 캘린더" in text
        assert "넓히거나 줄이지" in text

    @pytest.mark.parametrize("failure,status", [
        (subprocess.TimeoutExpired("claude", 1), "timeout"),
        (RuntimeError("boom"), "error:RuntimeError"),
        (subprocess.CompletedProcess([], 0, "not json", ""), "bad_output"),
        (subprocess.CompletedProcess([], 0, json.dumps({"is_error": True}), ""), "error:cli"),
        ({"refined": ""}, "bad_output"),
        ({"refined": "x", "resolved": "no", "unresolved": []}, "bad_output"),
    ])
    def test_the_plan_continues_with_the_original_text_even_if_refinement_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Any, status: str,
    ) -> None:
        monkeypatch.setenv(ps.REFINE_ENV, "separate")
        calls = Calls(plan=BRANCH_PLAN, refine=failure)
        record = _run(tmp_path, calls, "원문 요청")
        assert calls.planner_prompts == ["원문 요청"]
        assert record["status"] == "ok" and record["type"] == "branch"
        assert record["refine"]["status"] == status and "refined" not in record["refine"]

    def test_resolved_without_grounds_moves_to_unresolved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(ps.REFINE_ENV, "separate")
        guess = {"from": "3시", "to": "15:00", "basis": " "}
        calls = Calls(refine={**REFINE_OK, "resolved": [*REFINE_OK["resolved"], guess]})
        record = _run(tmp_path, calls)
        assert record["refine"]["resolved"] == REFINE_OK["resolved"]
        assert "3시" in record["refine"]["unresolved"]

    def test_plan_guideline_says_to_pass_estimates_as_assumed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(ps.REFINE_ENV, "separate")
        calls = Calls(refine=REFINE_OK)
        _run(tmp_path, calls)
        assert "assumed" in calls.planner_prompts[0]

    def test_picks_model_by_same_env_variable_as_plan(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ps.REFINE_ENV, "separate")
        monkeypatch.setenv(ps.PLAN_MODEL_ENV, "sonnet")
        assert _run(tmp_path, Calls(refine=REFINE_OK))["model"] == "sonnet"


class TestCombined:
    def test_schema_gets_the_refinement_field_as_required_and_one_call(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        result = ps.schema(False, None, False, "combined")
        for key in ps.REFINE_FIELDS:
            assert key in result["properties"] and key in result["required"]
        assert "refined" not in ps.schema(False, None, False, "separate")["properties"]
        monkeypatch.setenv(ps.REFINE_ENV, "combined")
        calls = Calls(plan={**BRANCH_PLAN, **REFINE_OK})
        record = _run(tmp_path, calls)
        assert calls.refine_prompts == [] and len(calls.planner_prompts) == 1
        assert record["refine"]["mode"] == "combined" and record["refine"]["status"] == "ok"
        assert record["refine"]["refined"] == REFINE_OK["refined"]
        assert not [key for key in ps.REFINE_FIELDS if key in record]
        assert record["type"] == "branch"

    def test_the_guideline_says_to_refine_first_and_comes_before_the_request_marker(self) -> None:
        text = ps.planner_prompt(False, None, False, None, "combined")
        assert text.endswith("\n[요청]\n") and "[입력 정제]" in text and "refined" in text
        assert text.index("[입력 정제]") < text.rindex("[요청]")

    def test_a_wrong_refinement_field_drops_only_that_field_and_keeps_the_plan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(ps.REFINE_ENV, "combined")
        record = _run(tmp_path, Calls(plan={**BRANCH_PLAN, "refined": 3, "resolved": [], "unresolved": []}))
        assert record["status"] == "ok" and len(record["branches"]) == 2
        assert record["refine"]["status"] == "bad_output" and "refined" not in record


class TestPlannerFixes:
    SOURCES: ClassVar[list[str]] = ["Read", "mcp__slack__search"]

    def test_origin_list_parsing(self) -> None:
        assert ps.sources_list({}) == []
        assert ps.sources_list({ps.SOURCES_ENV: "not json"}) == []
        assert ps.sources_list({ps.SOURCES_ENV: '{"a": 1}'}) == []
        assert ps.sources_list({ps.SOURCES_ENV: json.dumps(["a", "a", 3, " ", "b"])}) == ["a", "b"]

    def test_input_check_on_with_list_restricts_source_to_that_list(self) -> None:
        text = ps.planner_prompt(False, None, True, self.SOURCES)
        assert "mcp__slack__search" in text and "확인 필요" in text and "만들지 않는다" in text
        assert text.endswith("\n[요청]\n")

    def test_guideline_same_with_list_when_input_check_off(self) -> None:
        assert ps.planner_prompt(False, None, False, self.SOURCES) == ps.planner_prompt(False)
        assert ps.planner_prompt(False, None, True, None) == ps.planner_prompt(False, None, True, [])

    def test_ack_rule_allows_only_interpretation_and_todo(self) -> None:
        text = ps.planner_prompt(False, None, True)
        assert "공감" in text and "상담" in text and "요청에 없는 내용" in text

    def test_write_request_with_unclear_target_or_required_value_fills_ask_and_missing(self) -> None:
        text = ps.planner_prompt(False, None, True)
        assert "쓰기·전송·삭제" in text and "ask 는 비우지 않고" in text and "missing" in text

    def test_run_passes_the_environment_list_to_the_plan_call_guideline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, Any] = {}

        def fake_popen(cmd: list[str], **kwargs: Any) -> Any:
            class Proc:
                pid = 1
                returncode = 0

                def communicate(self, input: str | None = None, timeout: float | None = None) -> tuple[str, str]:  # noqa: A002
                    seen["input"] = input
                    return json.dumps({"structured_output": {"type": "short", "branches": []}}), ""

            seen["cmd"] = cmd
            return Proc()

        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        monkeypatch.setenv(ps.INTAKE_ENV, "1")
        monkeypatch.setenv(ps.SOURCES_ENV, json.dumps(self.SOURCES))
        ps._call_planner("요청", "haiku", 5)
        assert "mcp__slack__search" in seen["input"]
        monkeypatch.delenv(ps.SOURCES_ENV)
        ps._call_planner("요청", "haiku", 5)
        assert "mcp__slack__search" not in seen["input"]


class TestPipelineAndWiring:
    TOOLS = ToolSelection.allow(["Read", "mcp__slack__search"])

    def _pipeline(self, tmp_path: Path, **attrs: Any) -> Any:
        pipeline, _ = build_pipeline(responses=[], tmp_path=tmp_path)
        pipeline._plan_gate_responses = 3
        pipeline._plan_workflows = {}
        pipeline._plan_intake = False
        for key, value in attrs.items():
            setattr(pipeline, key, value)
        return pipeline

    def test_when_off_the_environment_is_the_same_as_now(self, tmp_path: Path) -> None:
        pipeline = self._pipeline(tmp_path)
        assert pipeline._plan_gate_env("owner", None, self.TOOLS) == {"PLAN_GATE": "3"}
        assert pipeline._plan_gate_env("owner", None) == {"PLAN_GATE": "3"}

    @pytest.mark.parametrize("mode", ["separate", "combined"])
    def test_the_refinement_mode_is_carried_in_the_environment(self, tmp_path: Path, mode: str) -> None:
        pipeline = self._pipeline(tmp_path, _plan_refine=mode)
        assert pipeline._plan_gate_env("owner", None)[ps.REFINE_ENV] == mode

    def test_unknown_mode_is_not_loaded(self, tmp_path: Path) -> None:
        pipeline = self._pipeline(tmp_path, _plan_refine="bogus")
        assert ps.REFINE_ENV not in pipeline._plan_gate_env("owner", None)

    def test_origin_list_is_loaded_only_when_input_check_is_on(self, tmp_path: Path) -> None:
        on = self._pipeline(tmp_path, _plan_intake=True)._plan_gate_env("owner", None, self.TOOLS)
        assert json.loads(on[ps.SOURCES_ENV]) == ["Read", "mcp__slack__search"]
        off = self._pipeline(tmp_path)._plan_gate_env("owner", None, self.TOOLS)
        assert ps.SOURCES_ENV not in off

    def test_does_not_load_the_source_list_if_there_are_no_tool_names(self, tmp_path: Path) -> None:
        pipeline = self._pipeline(tmp_path, _plan_intake=True)
        env = pipeline._plan_gate_env("owner", None, ToolSelection.unrestricted())
        assert ps.SOURCES_ENV not in env

    def test_config_default_is_turned_off(self) -> None:
        assert RuntimeSettings().plan_refine == ""

    def test_is_in_engine_environment_allowlist(self) -> None:
        for name in (ps.REFINE_ENV, ps.SOURCES_ENV):
            assert name in ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS

    def test_refined_record_does_not_cover_plan_field_even_with_input_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(ps.REFINE_ENV, "separate")
        monkeypatch.setenv(ps.INTAKE_ENV, "1")
        record = _run(tmp_path, Calls(plan={**BRANCH_PLAN, **INTAKE}, refine=REFINE_OK))
        assert record["ack"] == INTAKE["ack"] and record["refine"]["status"] == "ok"


class TestPlannerContext:
    """Intake and combined refine judge ask/missing from the thread, so the planner gets prior turns."""

    def test_input_check_alone_on_writes_preceding_conversation_next_to_plan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        transcript = str(tmp_path / "t.jsonl")
        Path(transcript).write_text(
            json.dumps({"type": "user", "message": {"content": "앞 질문"}}) + "\n", encoding="utf-8"
        )
        monkeypatch.setenv(ps.PLAN_GATE_ENV, "3")
        monkeypatch.setenv(ps.INTAKE_ENV, "1")
        ps.start({"transcript_path": transcript, "prompt": "후속"}, spawn=lambda *a, **k: None)
        assert "앞 질문" in ps.context_path(transcript).read_text(encoding="utf-8")

    def test_preceding_conversation_attached_to_plan_input_when_input_check_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(ps.INTAKE_ENV, "1")
        calls = Calls()
        _run(tmp_path, calls, "그거 왜 그래?", context="사용자: 어제 늦던데")
        assert "어제 늦던데" in calls.planner_prompts[0]

    def test_combined_refinement_attaches_previous_conversation_to_plan_input(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(ps.REFINE_ENV, "combined")
        calls = Calls()
        _run(tmp_path, calls, "그거 왜 그래?", context="사용자: 어제 늦던데")
        assert "어제 늦던데" in calls.planner_prompts[0]

    def test_with_everything_off_the_plan_input_is_the_request_as_is(self, tmp_path: Path) -> None:
        calls = Calls()
        _run(tmp_path, calls, "그거 왜 그래?", context="사용자: 어제 늦던데")
        assert calls.planner_prompts[0] == "그거 왜 그래?"


class TestCombinedRefineRules:
    """N3: combined refine added unstated targets and wrote unresolved guesses as settled (haiku 21/90)."""

    def test_combined_refinement_guideline_prohibits_adding_targets_not_in_original_and_fixing_unresolved(self) -> None:
        section = ps._COMBINED_REFINE_SECTION
        assert "원문에 없는 대상·지역·원천·기준·출력 형식·작업 범위를 더하지 않는다" in section
        assert "unresolved 에 적은 것을 refined 에 확정해 쓰지 않는다" in section
        assert "추정으로 채울 값은 assumed 에만 적는다" in section

    def test_combined_refinement_guideline_fills_grounded_estimate_as_assumed(self) -> None:
        section = ps._COMBINED_REFINE_SECTION
        assert "basis 가 아니다" not in section
        assert "확률 높은 추정은 assumed 에 적고 ack 에 밝힌 뒤 진행한다" in section


class TestAckAndMissingRules:
    """A live ack asked the user for a path while the turn went on and found the audit log
    by itself. The question was in the ack, and the missing value was one a tool could find."""

    def test_no_question_put_in_ack(self) -> None:
        assert "ack 에는 질문을 넣지 않는다. 되물을 것은 ask 에만 적는다" in ps._INTAKE_SECTION

    def test_a_value_findable_by_a_tool_is_not_missing(self) -> None:
        assert "파일 위치·설정 값·기록처럼 도구로 찾을 수 있는 값은 missing 이 아니다" in ps._INTAKE_SECTION
