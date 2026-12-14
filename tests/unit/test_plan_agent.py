"""Planner subagent helpers: text parser, prompt builder, settle_plan."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from slack_cli_agent.guard import plan_agent as pa
from slack_cli_agent.guard import plan_start as ps

PLAN: dict[str, Any] = {
    "type": "branch",
    "branches": [
        {"goal": "a", "source": "Read", "depends_on": [], "delegate": "none", "returns": "x"},
        {"goal": "b", "source": "Read", "depends_on": [1], "delegate": "none", "returns": "y"},
    ],
    "done_when": ["끝"],
    "inputs": [{"name": "n", "value": "v", "kind": "given", "reason": ""}],
    "ask": "",
    "output": {"form": "목록", "items": ["a"]},
    "work": "some",
}


@pytest.fixture(autouse=True)
def _intake_v2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ps.INTAKE_ENV, "1")
    monkeypatch.setenv(ps.INTAKE_SCHEMA_ENV, "2")
    monkeypatch.delenv(ps.REFINE_ENV, raising=False)
    monkeypatch.delenv(ps.STEPS_ENV, raising=False)


def _settle(plan: dict[str, Any], **kw: Any) -> dict[str, Any]:
    record: dict[str, Any] = {}
    args: dict[str, Any] = {
        "transcript": "/nonexistent/t.jsonl", "request": "r", "context": "",
        "candidates": {}, "mode": "", "intake": True,
    }
    args.update(kw)
    ps.settle_plan(plan, record, **args)
    return record


class TestParseText:
    def test_plain_json(self) -> None:
        status, plan = pa.parse_text(json.dumps(PLAN))
        assert status == "ok" and plan is not None and plan["type"] == "branch"
        assert "cost_usd" not in plan

    def test_code_fence(self) -> None:
        status, plan = pa.parse_text("```json\n" + json.dumps(PLAN) + "\n```")
        assert status == "ok" and plan is not None

    def test_trailing_text(self) -> None:
        status, plan = pa.parse_text(json.dumps(PLAN) + "\n이상입니다 {끝}")
        assert status == "ok" and plan is not None

    def test_garbage(self) -> None:
        assert pa.parse_text("계획 없음") == ("bad_output", None)
        assert pa.parse_text("{not json") == ("bad_output", None)
        assert pa.parse_text("") == ("bad_output", None)

    def test_invalid_type(self) -> None:
        assert pa.parse_text(json.dumps({**PLAN, "type": "weird"})) == ("bad_output", None)

    def test_branches_not_list(self) -> None:
        assert pa.parse_text(json.dumps({**PLAN, "branches": "x"})) == ("bad_output", None)

    def test_non_object(self) -> None:
        assert pa.parse_text("[1, 2]") == ("bad_output", None)

    def test_count_note_matches_cli_parse(self) -> None:
        odd = {**PLAN, "type": "short"}
        _, plan = pa.parse_text(json.dumps(odd))
        assert plan is not None and plan["count_note"] == "short:2"

    def test_same_validity_as_cli_parse(self) -> None:
        event = json.dumps({"type": "result", "structured_output": PLAN, "total_cost_usd": 0.1})
        _, cli = ps.parse(event)
        _, text = pa.parse_text(json.dumps(PLAN))
        assert cli is not None and text is not None
        assert {k: v for k, v in cli.items() if k != "cost_usd"} == text


class TestSettlePlan:
    def test_caps_inputs_at_six(self) -> None:
        inputs = [{"name": f"n{i}", "value": "v", "kind": "given", "reason": ""} for i in range(7)]
        plan = {**PLAN, "inputs": inputs}
        record = _settle(plan)
        assert len(record["inputs"]) == 6

    def test_missing_ask_is_ok(self) -> None:
        plan = {k: v for k, v in PLAN.items() if k != "ask"}
        _, parsed = pa.parse_text(json.dumps(plan))
        assert parsed is not None
        record = _settle(parsed)
        assert "ask" not in record and record["type"] == "branch"

    def test_ask_forced_empty_without_ask_input(self) -> None:
        record = _settle({**PLAN, "ask": "무엇?"})
        assert record["ask"] == "" and record["intake_fixed"] == ["ask"]

    def test_steps_popped_when_off(self) -> None:
        record = _settle({**PLAN, "steps": [{"do": "x"}]})
        assert "steps" not in record

    def test_run_record_equals_settle(self, tmp_path: Any) -> None:
        transcript = str(tmp_path / "t.jsonl")
        ps.prompt_path(transcript).write_text("요청", encoding="utf-8")
        event = json.dumps({"type": "result", "structured_output": PLAN, "total_cost_usd": 0.1})

        class Proc:
            stdout = event

        record = ps.run(transcript, caller=lambda *_a: Proc())
        expected = _settle(
            {**PLAN, "cost_usd": 0.1}, transcript=transcript, request="요청",
        )
        for key, value in expected.items():
            assert record[key] == value


class TestAgentPrompt:
    def _prompts(self) -> list[str]:
        combos = [
            {"intake": True, "intake_version": 2},
            {"intake": True, "intake_version": 1},
            {"intake": False},
        ]
        return [
            pa.agent_prompt(
                delegation=True, workflows={"w": "d"}, sources=["Read", "Grep"], **combo,
            )
            for combo in combos
        ]

    def test_no_ack_intent_or_request_marker(self) -> None:
        for text in self._prompts():
            assert not re.search(r"\back\b", text)
            assert "- intent :" not in text
            assert "[요청]" not in text

    def test_keeps_other_intake_fields(self) -> None:
        text = self._prompts()[0]
        assert "- inputs :" in text and "- work :" in text and "- output :" in text

    def test_output_format_line_last(self) -> None:
        for text in self._prompts():
            last = text.rstrip("\n").splitlines()[-1]
            assert last.startswith("[출력] 첫 줄부터 JSON 객체 하나만 출력한다.")
            assert "JSON" in last and "코드펜스" in last

    def test_drift_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        drifted = ps._INTAKE_SECTION_V2.replace("- intent :", "- purpose :")
        monkeypatch.setattr(ps, "_INTAKE_SECTION_V2", drifted)
        with pytest.raises(ValueError):
            pa.agent_prompt(intake=True, intake_version=2)

    def test_work_clause_drift_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        drifted = ps._INTAKE_SECTION_V2.replace(ps._WORK_FIELD_LINE, "- work : x\n")
        monkeypatch.setattr(ps, "_INTAKE_SECTION_V2", drifted)
        with pytest.raises(ValueError):
            pa.agent_prompt(intake=True, intake_version=2)

    def test_combined_refine_has_no_ack(self) -> None:
        text = pa.agent_prompt(intake=True, intake_version=2, refine="combined")
        assert not re.search(r"\back\b", text) and "[입력 정제]" in text


class TestOutputFormatLine:
    """Agent mode has no --json-schema: the closing line must name every key the
    schema would have required, so features reading those keys get them."""

    LEGACY_V2 = (
        "[출력] 첫 줄부터 JSON 객체 하나만 출력한다. 설명·코드펜스 없음. 키는 type, branches, done_when, "
        "inputs, ask, output, work 다. branches 원소는 goal, source, depends_on, delegate, returns 다. "
        "inputs 는 최대 6개다\n"
    )

    def test_v2_intake_line_is_unchanged(self) -> None:
        assert pa.output_format_line(intake=True, intake_version=2) == self.LEGACY_V2

    @pytest.mark.parametrize(
        "kwargs",
        [
            {},
            {"intake": True},
            {"intake": True, "intake_version": 2},
            {"steps": True},
            {"workflows": {"deep": "깊은 조사"}},
            {"refine": "combined"},
            {"intake": True, "intake_version": 2, "steps": True, "workflows": {"deep": "x"}, "refine": "combined"},
        ],
    )
    def test_every_required_schema_key_is_named(self, kwargs: dict[str, Any]) -> None:
        line = pa.output_format_line(**kwargs)
        keys_part = line.split("키는 ", 1)[1].split(" 다.", 1)[0]
        named = {key.strip() for key in keys_part.split(",")}
        required = set(ps.schema(**kwargs)["required"]) - {"intent", "ack"}
        assert required <= named

    def test_steps_line_names_step_fields(self) -> None:
        line = pa.output_format_line(steps=True)
        assert "steps 원소는 do, tool, approval 다" in line

    def test_prompt_ends_with_the_line_for_its_features(self) -> None:
        text = pa.agent_prompt(steps="[단계]\n", workflows={"deep": "x"})
        assert text.endswith(pa.output_format_line(workflows={"deep": "x"}, steps=True))
