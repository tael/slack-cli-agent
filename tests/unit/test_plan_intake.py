from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_pipeline import build_pipeline, make_ctx, ok_response

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy
from slack_cli_agent.guard import plan_start as ps
from slack_cli_agent.guard.pretool import plan_gate

# sha256 of the prompt and sorted-key schema JSON before the intake switch existed.
BASE_SHA = {
    False: ("49b6b0ffcded97def19997548aa369f1bd29ae27dd18de51b0caa1ed20b42b6b",
            "2a439752d57724f624e47cdf6db9d88f58ba9a481f0ce79fed1d436aad10ba32"),
    True: ("4f896e8b3586779427fc15c2c5a31282593681850f21e0a042439922c7972374",
           "410bffff3883bed31dec7323989e8b0e5518a6fcf855db595c2727d9fbc4f5c1"),
}
INTAKE: dict[str, Any] = {
    "intent": "서울 날씨 확인", "assumed": ["오늘 기준"], "missing": [], "ask": "",
    "expected_output": "한 줄 요약", "ack": "오늘 서울 기준으로 날씨를 확인해볼게요",
    "checks": [{"what": "기온 수치가 있다", "how": "웹 조회 결과"}],
}
BRANCH_PLAN: dict[str, Any] = {
    "type": "branch",
    "branches": [
        {"goal": "a", "source": "s", "depends_on": [], "delegate": "none", "returns": "수치"},
        {"goal": "b", "source": "s", "depends_on": [], "delegate": "none", "returns": "목록"},
    ],
}
SHORT_PLAN: dict[str, Any] = {"status": "ok", "type": "short", "branches": [], "finished_at": 9e9}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _cli(plan: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    out = json.dumps({"is_error": False, "structured_output": plan, "total_cost_usd": 0.001})
    return subprocess.CompletedProcess([], 0, out, "")


def _run(tmp_path: Path, plan: dict[str, Any]) -> dict[str, Any]:
    transcript = str(tmp_path / "s.jsonl")
    ps.prompt_path(transcript).write_text("요청", encoding="utf-8")
    return ps.run(transcript, caller=lambda *_: _cli(plan))


class TestNoExternalSystemNames:
    @pytest.mark.parametrize("delegation", [False, True])
    @pytest.mark.parametrize("intake_version", [1, 2])
    @pytest.mark.parametrize("refine", ["", "combined"])
    @pytest.mark.parametrize("with_steps", [False, True])
    def test_common_prompt_has_no_external_system_name(
        self, delegation: bool, intake_version: int, refine: str, with_steps: bool,
    ) -> None:
        section = ps.steps_section([], ["Read"]) if with_steps else ""
        text = ps.planner_prompt(
            delegation, {"deep": "d"}, True, ["Read", "Grep"], refine, intake_version, section,
        ).lower()
        for name in ("노션", "notion", "지라", "jira"):
            assert text.count(name) == 0

    def test_source_list_section_prohibits_names_outside_list_in_ack(self) -> None:
        assert "목록에 없는 시스템 이름은 ack 에도 적지 않는다" in ps.sources_section(["Read"])


class TestPlanSourcesEnv:
    def _pipeline(self, tmp_path: Path, skills_dir: Path | None) -> Any:
        from slack_cli_agent.engine.tool_selection import ToolSelection

        pipeline, _ = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline._plan_intake = True
        pipeline._plan_gate_responses = 3
        pipeline._plan_skills_dir = skills_dir
        return pipeline, ToolSelection.allow(["Read", "vault"])

    def test_skill_name_is_loaded_after_tool_name_without_duplicates(self, tmp_path: Path) -> None:
        for name in ("vault", "browser"):
            (tmp_path / "skills" / name).mkdir(parents=True)
            (tmp_path / "skills" / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")
        pipeline, tools = self._pipeline(tmp_path, tmp_path / "skills")
        env = pipeline._plan_gate_env("owner", None, tools)
        assert json.loads(env[ps.SOURCES_ENV]) == ["Read", "vault", "browser"]

    @pytest.mark.parametrize("delegates", [True, False])
    def test_skill_names_reach_the_hooks_on_a_delegating_turn_without_steps(
        self, tmp_path: Path, delegates: bool,
    ) -> None:
        from slack_cli_agent.guard.pretool import plan_gate

        (tmp_path / "skills" / "google-calendar").mkdir(parents=True)
        (tmp_path / "skills" / "google-calendar" / "SKILL.md").write_text("---\nname: google-calendar\n---\n")
        pipeline, tools = self._pipeline(tmp_path, tmp_path / "skills")
        pipeline._can_delegate = lambda _tools: delegates
        env = pipeline._plan_gate_env("owner", None, tools)
        assert (plan_gate.skill_names(env) == {"google-calendar"}) is delegates

    def test_only_tool_names_are_loaded_when_skill_directory_missing(self, tmp_path: Path) -> None:
        pipeline, tools = self._pipeline(tmp_path, None)
        env = pipeline._plan_gate_env("owner", None, tools)
        assert json.loads(env[ps.SOURCES_ENV]) == ["Read", "vault"]


class TestSwitchOffIsUnchanged:
    @pytest.mark.parametrize("delegation", [False, True])
    def test_when_off_schema_and_guideline_equal_the_pre_change_bytes(self, delegation: bool) -> None:
        prompt_sha, schema_sha = BASE_SHA[delegation]
        assert _sha(ps.planner_prompt(delegation)) == prompt_sha
        assert _sha(ps.planner_prompt(delegation, None, False)) == prompt_sha
        assert _sha(json.dumps(ps.schema(delegation), sort_keys=True)) == schema_sha
        assert _sha(json.dumps(ps.schema(delegation, None, False), sort_keys=True)) == schema_sha

    def test_constant_stays_as_is(self) -> None:
        assert ps.planner_prompt(False) == ps.PLANNER_PROMPT
        assert ps.schema(False) == ps.SCHEMA

    def test_environment_value_resolution(self) -> None:
        assert not ps.intake_enabled({})
        assert not ps.intake_enabled({ps.INTAKE_ENV: "0"})
        assert not ps.intake_enabled({ps.INTAKE_ENV: " "})
        assert ps.intake_enabled({ps.INTAKE_ENV: "1"})


class TestSwitchOn:
    def test_schema_gets_fields_and_required(self) -> None:
        result = ps.schema(False, None, True)
        for key in ("intent", "missing", "ask", "ack"):
            assert key in result["properties"] and key in result["required"]
        assert result["properties"]["checks"]["items"]["required"] == ["what", "how"]

    def test_guideline_precedes_the_request_marker_and_states_interpretation_disclosure_and_tool_checks(self) -> None:
        text = ps.planner_prompt(False, None, True)
        assert text.endswith("\n[요청]\n")
        assert text.startswith(ps.planner_prompt(False)[: -len("\n[요청]\n")])
        assert "ack" in text and "추정한 해석" in text and "도구 결과로 확인되는 조건만" in text

    def test_with_workflow_it_attaches_after_workflow(self) -> None:
        text = ps.planner_prompt(False, {"deep": "기본"}, True)
        assert text.index("[workflow 후보]") < text.index("[입력 점검]") < text.rindex("[요청]")


class TestRun:
    def test_normal_fields_remain_in_the_plan_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ps.INTAKE_ENV, "1")
        record = _run(tmp_path, {**BRANCH_PLAN, **INTAKE})
        assert record["status"] == "ok"
        assert {key: record[key] for key in ps.INTAKE_FIELDS} == INTAKE
        assert "intake_dropped" not in record

    @pytest.mark.parametrize("bad", [
        {"intent": 3}, {"assumed": "x"}, {"missing": [1]}, {"ack": None},
        {"checks": [{"what": "a"}]}, {"checks": "x"},
    ])
    def test_discards_only_wrong_field_and_keeps_status_and_plan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: dict[str, Any],
    ) -> None:
        monkeypatch.setenv(ps.INTAKE_ENV, "1")
        record = _run(tmp_path, {**BRANCH_PLAN, **INTAKE, **bad})
        key = next(iter(bad))
        assert record["status"] == "ok" and record["type"] == "branch" and len(record["branches"]) == 2
        assert key not in record and record["intake_dropped"] == [key]
        assert all(other in record for other in ps.INTAKE_FIELDS if other != key)

    def test_when_off_fields_emitted_by_the_model_are_not_recorded_either(self, tmp_path: Path) -> None:
        record = _run(tmp_path, {**BRANCH_PLAN, **INTAKE})
        assert record["status"] == "ok"
        assert not [key for key in ps.INTAKE_FIELDS if key in record]
        assert "intake_dropped" not in record


class TestInjectionUnchanged:
    def test_plan_gate_does_not_inject_new_field_values(self) -> None:
        plan = {**BRANCH_PLAN, **INTAKE, "intent": "의도값", "missing": ["빠진값"], "ask": "질문값", "ack": "응답값"}
        for text in (plan_gate.render(plan, intake=True), plan_gate.render_compact(plan)):
            for value in ("의도값", "빠진값", "질문값", "응답값"):
                assert value not in text


class TestPipeline:
    def _pipeline(self, tmp_path: Path, plan: Any, *, intake: bool = True, workflows: Any = None) -> tuple[Any, Any]:
        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        pipeline._plan_intake = intake
        pipeline._plan_workflows = dict(workflows or {})
        pipeline._plan_result = lambda engine, session, workdir=None: plan
        return pipeline, deps

    def test_loads_1_into_the_environment(self, tmp_path: Path) -> None:
        pipeline, _ = self._pipeline(tmp_path, None)
        pipeline._plan_gate_responses = 3
        assert pipeline._plan_gate_env("owner", None) == {"PLAN_GATE": "3", ps.INTAKE_ENV: "1"}

    def test_when_off_it_is_not_loaded_into_the_environment(self, tmp_path: Path) -> None:
        pipeline, _ = self._pipeline(tmp_path, None, intake=False)
        pipeline._plan_gate_responses = 3
        assert pipeline._plan_gate_env("owner", None) == {"PLAN_GATE": "3"}

    def test_remains_in_the_row_even_without_a_workflow_candidate(self, tmp_path: Path) -> None:
        pipeline, deps = self._pipeline(tmp_path, {**SHORT_PLAN, **INTAKE})
        pipeline.handle(make_ctx())
        rec = deps["audit"].records[0]
        assert rec["plan_status"] == "ok"
        assert rec["plan_intent"] == INTAKE["intent"] and rec["plan_ack"] == INTAKE["ack"]
        assert rec["plan_assumed"] == ["오늘 기준"] and "plan_missing" not in rec and "plan_ask" not in rec
        assert rec["plan_checks_count"] == 1 and rec["plan_checks"] == INTAKE["checks"]
        assert "plan_workflow_id" not in rec

    def test_a_long_string_is_truncated(self, tmp_path: Path) -> None:
        plan = {**SHORT_PLAN, **INTAKE, "ack": "가" * 1000, "assumed": ["나" * 500] * 9}
        pipeline, deps = self._pipeline(tmp_path, plan)
        pipeline.handle(make_ctx())
        rec = deps["audit"].records[0]
        assert len(rec["plan_ack"]) == 300 and len(rec["plan_assumed"]) == 5 and len(rec["plan_assumed"][0]) == 100

    def test_when_off_and_no_candidates_there_is_no_field(self, tmp_path: Path) -> None:
        pipeline, deps = self._pipeline(tmp_path, {**SHORT_PLAN, **INTAKE}, intake=False)
        pipeline.handle(make_ctx())
        assert not [key for key in deps["audit"].records[0] if key.startswith("plan_")]

    def test_both_remain_even_with_workflow(self, tmp_path: Path) -> None:
        plan = {**SHORT_PLAN, **INTAKE, "workflow": "deep", "workflow_confidence": "low", "workflow_reason": "r"}
        pipeline, deps = self._pipeline(tmp_path, plan, workflows={"deep": "기본"})
        pipeline.handle(make_ctx())
        rec = deps["audit"].records[0]
        assert rec["plan_workflow_id"] == "deep" and rec["plan_intent"] == INTAKE["intent"]


class TestWiring:
    def test_config_default_is_turned_off(self) -> None:
        assert RuntimeSettings().plan_intake is False

    def test_is_in_engine_environment_allowlist(self) -> None:
        assert ps.INTAKE_ENV in ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS
