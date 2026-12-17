"""Record-only workflow classification of the plan call.

When plan_start receives candidate workflows it writes workflow,
workflow_confidence and workflow_reason to plan.json in the same call. The
plan_gate injection text and model/tool behavior are unchanged; the pipeline
stores the result in the request row's plan_* fields.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from planner_reply import plan_env, settle
from test_application import FakeSlackClient, write_profile
from test_pipeline import build_pipeline, make_ctx, ok_response

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.core.application import Application
from slack_cli_agent.guard import plan_start as ps
from slack_cli_agent.guard.pretool import plan_gate
from slack_cli_agent.prompt.sections import CompositionContext

CANDIDATES = {
    "deep": "쓸 때: 기본값. 짧다고 가볍게 다루지 않는다",
    "web-lookup": "쓸 때: 웹에서 답이 나오는 조회. 예시 발화 \"오늘 서울 날씨\"",
}
BRANCH_PLAN: dict[str, Any] = {
    "type": "branch",
    "branches": [
        {"goal": "a", "source": "s", "depends_on": [], "delegate": "none", "returns": "수치"},
        {"goal": "b", "source": "s", "depends_on": [], "delegate": "none", "returns": "목록"},
    ],
}
CLASSIFIED = {**BRANCH_PLAN, "workflow": "web-lookup", "workflow_confidence": "high",
              "workflow_reason": "날씨 조회"}


@pytest.fixture
def with_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ps.WORKFLOWS_ENV, json.dumps(CANDIDATES, ensure_ascii=False))


class TestSchemaAndPrompt:
    def test_schema_and_guidelines_are_the_same_as_existing_when_there_are_no_candidates(self) -> None:
        assert ps.schema(False, None) == ps.schema(False)
        assert "workflow" not in ps.schema(False)["properties"]
        assert ps.planner_prompt(False, None) == ps.planner_prompt(False) == ps.PLANNER_PROMPT
        assert ps.planner_prompt(False, {}) == ps.PLANNER_PROMPT

    def test_enum_and_required_field_appear_when_there_are_candidates(self) -> None:
        s = ps.schema(False, CANDIDATES)
        assert s["properties"]["workflow"]["enum"] == ["deep", "web-lookup"]
        assert s["properties"]["workflow_confidence"]["enum"] == ["low", "medium", "high"]
        assert {"workflow", "workflow_confidence", "workflow_reason"} <= set(s["required"])
        assert "type" in s["required"] and "branches" in s["required"]

    def test_the_guideline_has_candidates_and_explanation_and_the_request_marker_is_last(self) -> None:
        text = ps.planner_prompt(False, CANDIDATES)
        assert "- web-lookup : 쓸 때: 웹에서 답이 나오는 조회" in text
        assert "확신이 낮으면 workflow 는 deep" in text
        assert text.endswith("[요청]\n")
        assert text.index("[workflow 후보]") < text.rindex("[요청]")

    def test_writes_grounds_length_restriction_in_guideline(self) -> None:
        assert "40자 이내" in ps.planner_prompt(False, CANDIDATES)

    def test_environment_value_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert ps.workflow_candidates({}) == {}
        assert ps.workflow_candidates({ps.WORKFLOWS_ENV: "깨짐"}) == {}
        assert ps.workflow_candidates({ps.WORKFLOWS_ENV: "[1]"}) == {}
        assert ps.workflow_candidates({ps.WORKFLOWS_ENV: json.dumps({"a": " 한  줄 ", "b": 3})}) == {"a": "한 줄"}


class TestSettle:
    def test_classification_is_left_in_plan_file(
        self, tmp_path: Path, with_candidates: None, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        saved = settle(monkeypatch, str(tmp_path / "s.jsonl"), CLASSIFIED)
        assert saved["status"] == "ok"
        assert saved["workflow"] == "web-lookup"
        assert saved["workflow_confidence"] == "high"
        assert saved["workflow_reason"] == "날씨 조회"
        assert "workflow_error" not in saved

    def test_discards_values_outside_candidates_and_records_reason(
        self, tmp_path: Path, with_candidates: None, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        saved = settle(monkeypatch, str(tmp_path / "s.jsonl"), {**CLASSIFIED, "workflow": "없는-것"})
        assert saved["status"] == "ok" and saved["workflow_error"] == "invalid"
        assert "workflow" not in saved and "workflow_confidence" not in saved

    def test_discards_confidence_value_out_of_range(
        self, tmp_path: Path, with_candidates: None, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        saved = settle(
            monkeypatch, str(tmp_path / "s.jsonl"), {**CLASSIFIED, "workflow_confidence": "확실"},
        )
        assert saved["workflow_error"] == "invalid" and "workflow" not in saved

    def test_does_not_record_model_classification_when_there_are_no_candidates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv(ps.WORKFLOWS_ENV, raising=False)
        saved = settle(monkeypatch, str(tmp_path / "s.jsonl"), CLASSIFIED)
        assert saved["status"] == "ok"
        assert not {"workflow", "workflow_confidence", "workflow_reason", "workflow_error"} & set(saved)

    def test_missing_classification_stays_not_classified_with_candidates(
        self, tmp_path: Path, with_candidates: None, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        saved = settle(monkeypatch, str(tmp_path / "s.jsonl"), BRANCH_PLAN)
        assert saved["workflow_error"] == "invalid" and "workflow" not in saved


def _line(role: str, content: Any, **extra: Any) -> str:
    return json.dumps({"type": role, "message": {"role": role, "content": content}, **extra}, ensure_ascii=False)


class TestRecentContext:
    def _write(self, tmp_path: Path, lines: list[str]) -> str:
        path = tmp_path / "t.jsonl"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(path)

    def test_first_turn_is_an_empty_string(self, tmp_path: Path) -> None:
        assert ps.recent_context(str(tmp_path / "없음.jsonl"), "질문") == ""
        assert ps.recent_context(self._write(tmp_path, []), "질문") == ""

    def test_holds_last_user_and_bot_messages_oldest_first_without_tool_round_trips(self, tmp_path: Path) -> None:
        path = self._write(tmp_path, [
            _line("user", "머리말 " * 5 + "\n\n첫 질문"),
            _line("assistant", [{"type": "thinking", "thinking": "x"}]),
            _line("assistant", [{"type": "tool_use", "name": "Bash"}]),
            _line("user", [{"type": "tool_result", "content": "결과"}]),
            _line("assistant", [{"type": "text", "text": "첫 답"}]),
            _line("user", "Stop hook feedback:\n고쳐라"),
        ])
        text = ps.recent_context(path, "후속")
        assert text.splitlines()[-1] == "봇: 첫 답"
        assert text.splitlines()[0].startswith("사용자:") and text.splitlines()[0].endswith("첫 질문")
        assert "Stop hook" not in text and "결과" not in text and len(text.splitlines()) == 2

    def test_removes_the_current_prompt_if_it_is_already_recorded(self, tmp_path: Path) -> None:
        path = self._write(tmp_path, [
            _line("user", "머리\n\n첫 질문"), _line("assistant", [{"type": "text", "text": "첫 답"}]),
            _line("user", "머리\n\n후속 질문입니다"),
        ])
        assert "후속 질문입니다" not in ps.recent_context(path, "머리\n\n후속 질문입니다")

    def test_there_are_upper_bounds_on_message_count_and_length(self, tmp_path: Path) -> None:
        lines = [_line("assistant", [{"type": "text", "text": f"{i}번 " + "가" * 900}]) for i in range(10)]
        text = ps.recent_context(self._write(tmp_path, lines), "q")
        assert len(text.splitlines()) == ps.CONTEXT_MESSAGES
        assert len(text) <= ps.CONTEXT_TOTAL_CHARS
        assert "9번" in text
        rows = text.splitlines()
        assert all(len(row) <= ps.CONTEXT_MESSAGE_CHARS + 10 for row in rows[:-1])
        assert len(rows[-1]) <= ps.CONTEXT_LAST_BOT_CHARS + 10

    def test_the_last_bot_reply_keeps_both_before_and_after_so_choices_are_visible(self, tmp_path: Path) -> None:
        reply = "결론입니다 " + "가" * 2_000 + " 질문 : 무엇을 할까 1. 삭제 2. 유지"
        path = self._write(tmp_path, [
            _line("assistant", [{"type": "text", "text": reply}]),
            _line("assistant", [{"type": "text", "text": reply}]),
        ])
        rows = ps.recent_context(path, "1").splitlines()
        assert rows[-1].startswith("봇: 결론입니다") and rows[-1].endswith("1. 삭제 2. 유지")
        assert len(rows[-1]) > len(rows[0])  # the newest reply keeps the larger budget

    def test_skips_subagent_lines_and_broken_lines(self, tmp_path: Path) -> None:
        path = self._write(tmp_path, [
            "깨짐", _line("assistant", [{"type": "text", "text": "서브"}], isSidechain=True),
            _line("assistant", [{"type": "text", "text": "본 답"}]),
        ])
        assert ps.recent_context(path, "q") == "봇: 본 답"


class TestStart:
    def _data(self, tmp_path: Path) -> dict[str, Any]:
        return {"transcript_path": str(tmp_path / "s.jsonl"), "prompt": "후속 질문"}

    def _run(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, candidates: bool) -> str:
        monkeypatch.setenv("PLAN_GATE", "3")
        monkeypatch.setenv("AGENT_DELEGATION", "1")
        if candidates:
            monkeypatch.setenv(ps.WORKFLOWS_ENV, json.dumps(CANDIDATES))
        (tmp_path / "s.jsonl").write_text(
            _line("assistant", [{"type": "text", "text": "앞 답"}]) + "\n", encoding="utf-8")
        assert ps.start(self._data(tmp_path)) == "agent"
        return str(tmp_path / "s.jsonl")

    def test_writes_context_file_when_there_are_candidates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        transcript = self._run(tmp_path, monkeypatch, candidates=True)
        assert ps.context_path(transcript).read_text(encoding="utf-8") == "봇: 앞 답"

    def test_does_not_read_context_when_no_candidates(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        transcript = self._run(tmp_path, monkeypatch, candidates=False)
        assert not ps.context_path(transcript).exists()

    def test_previous_request_context_file_is_deleted(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        transcript = str(tmp_path / "s.jsonl")
        ps.context_path(transcript).write_text("낡음", encoding="utf-8")
        self._run(tmp_path, monkeypatch, candidates=False)
        assert not ps.context_path(transcript).exists()


class TestInjectionUnchanged:
    def test_classification_field_does_not_affect_injection_phrase(self) -> None:
        assert plan_gate.render(CLASSIFIED) == plan_gate.render(BRANCH_PLAN)
        assert "workflow" not in plan_gate.render(CLASSIFIED)

    def test_does_not_inject_if_only_classification_and_short_answer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PLAN_GATE", "3")
        monkeypatch.setenv("AGENT_DELEGATION", "1")
        transcript = str(tmp_path / "s.jsonl")
        short = {"status": "ok", "type": "short", "branches": [], "finished_at": 9e9,
                 "workflow": "deep", "workflow_confidence": "low", "workflow_reason": "r"}
        plan_gate.plan_path(transcript)
        Path(plan_gate.plan_path(transcript)).write_text(json.dumps(short), encoding="utf-8")
        assert plan_gate.decide({"transcript_path": transcript}, now=9e9)[0] == "short"



def _plan(**kw: Any) -> dict[str, Any]:
    return {"status": "ok", "type": "short", "branches": [], "finished_at": 9e9, **kw}


def _pipeline(tmp_path: Path, plan: Any, *, candidates: Any = CANDIDATES) -> tuple[Any, Any, list[tuple[str, str]]]:
    asked: list[tuple[str, str]] = []

    def reader(engine: str, session: str, workdir: Any = None) -> Any:
        asked.append((engine, session))
        if isinstance(plan, Exception):
            raise plan
        return plan

    pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
    pipeline._plan_workflows = dict(candidates or {})
    pipeline._plan_result = reader
    return pipeline, deps, asked


class TestAuditFields:
    def test_classification_present_leaves_id_confidence_and_grounds(self, tmp_path: Path) -> None:
        pipeline, deps, asked = _pipeline(tmp_path, _plan(
            workflow="web-lookup", workflow_confidence="high", workflow_reason="날씨"))
        pipeline.handle(make_ctx())
        rec = deps["audit"].records[0]
        assert rec["plan_workflow_id"] == "web-lookup"
        assert rec["plan_workflow_confidence"] == "high"
        assert rec["plan_workflow_reason"] == "날씨"
        assert rec["plan_status"] == "ok"
        assert asked and asked[0][1]

    @pytest.mark.parametrize("status", ["timeout", "error:cli", "bad_output"])
    def test_unfinished_or_failed_plan_leaves_only_status(self, tmp_path: Path, status: str) -> None:
        pipeline, deps, _ = _pipeline(tmp_path, {"status": status, "started_at": 9e9})
        pipeline.handle(make_ctx())
        rec = deps["audit"].records[0]
        assert rec["plan_status"] == status
        assert "plan_workflow_id" not in rec

    def test_plan_still_pending_is_recorded_as_short(self, tmp_path: Path) -> None:
        pipeline, deps, _ = _pipeline(tmp_path, {"status": "pending", "started_at": 9e9})
        pipeline.handle(make_ctx())
        assert deps["audit"].records[0]["plan_status"] == "short"

    def test_plan_succeeded_but_no_classification_gives_ok_no_workflow(self, tmp_path: Path) -> None:
        pipeline, deps, _ = _pipeline(tmp_path, _plan(workflow_error="invalid"))
        pipeline.handle(make_ctx())
        assert deps["audit"].records[0]["plan_status"] == "ok_no_workflow"

    def test_fallback_engine_reads_the_plan_by_the_engine_name_to_run_this_turn(self, tmp_path: Path) -> None:
        pipeline, _, asked = _pipeline(tmp_path, _plan(workflow="web-lookup",
                                                          workflow_confidence="high", workflow_reason="r"))

        class _Fallback(type(pipeline._engine)):  # type: ignore[misc]
            name = "fallback"

            def serving_name(self) -> str:
                return "claude"

        pipeline._engine = _Fallback()
        pipeline.handle(make_ctx())
        assert asked and {a[0] for a in asked} == {"claude"}

    def test_no_plan_file_gives_no_plan_file(self, tmp_path: Path) -> None:
        pipeline, deps, _ = _pipeline(tmp_path, None)
        pipeline.handle(make_ctx())
        assert deps["audit"].records[0]["plan_status"] == "no_plan_file"

    def test_plan_finished_before_this_request_is_stale(self, tmp_path: Path) -> None:
        pipeline, deps, _ = _pipeline(tmp_path, _plan(finished_at=1.0, workflow="deep",
                                                      workflow_confidence="low", workflow_reason="r"))
        pipeline.handle(make_ctx())
        rec = deps["audit"].records[0]
        assert rec["plan_status"] == "stale" and "plan_workflow_id" not in rec

    def test_swallows_read_exception_and_read_error(self, tmp_path: Path) -> None:
        pipeline, deps, _ = _pipeline(tmp_path, RuntimeError("고장"))
        outcome = pipeline.handle(make_ctx())
        assert outcome.ok is True
        assert deps["audit"].records[0]["plan_status"] == "read_error"

    def test_does_not_write_the_field_when_there_are_no_candidates(self, tmp_path: Path) -> None:
        pipeline, deps, asked = _pipeline(tmp_path, _plan(), candidates={})
        pipeline.handle(make_ctx())
        assert not [k for k in deps["audit"].records[0] if k.startswith("plan_")]
        assert asked == []

    def test_does_not_write_field_when_no_reading_function(self, tmp_path: Path) -> None:
        pipeline, deps, _ = _pipeline(tmp_path, _plan())
        pipeline._plan_result = None
        pipeline.handle(make_ctx())
        assert not [k for k in deps["audit"].records[0] if k.startswith("plan_")]


class TestPipelineEnv:
    def test_carries_them_in_the_environment_as_json_when_there_are_candidates(self, tmp_path: Path) -> None:
        pipeline, _, _ = _pipeline(tmp_path, None)
        pipeline._plan_gate_responses = 3
        env = plan_env(pipeline)
        assert json.loads(env[ps.WORKFLOWS_ENV]) == CANDIDATES
        assert env["PLAN_GATE"] == "3"

    def test_does_not_load_on_turn_with_plan_flow_off(self, tmp_path: Path) -> None:
        pipeline, _, _ = _pipeline(tmp_path, None)
        pipeline._plan_gate_responses = 0
        assert plan_env(pipeline) == {}

    def test_carries_only_plan_gate_when_there_are_no_candidates(self, tmp_path: Path) -> None:
        pipeline, _, _ = _pipeline(tmp_path, None, candidates={})
        pipeline._plan_gate_responses = 3
        assert ps.WORKFLOWS_ENV not in plan_env(pipeline) and plan_env(pipeline)["PLAN_GATE"] == "3"

    def test_is_in_engine_environment_allowlist(self) -> None:
        from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy

        assert ps.WORKFLOWS_ENV in ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS


class TestRegistryCandidates:
    def test_a_disabled_registry_is_an_empty_candidate(self) -> None:
        from slack_cli_agent.registry.workflows import WorkflowRegistry, classification_candidates

        assert classification_candidates(WorkflowRegistry(False, "x", {}, ())) == {}



#: sha256 of the production assembled instructions.
#: Change it deliberately when a change edits the instructions.
GOLDEN = {
    "owner-chat": "8770520294092a7387313bb3a7a73d11601bd8feb50deafc3c16729de7a387dd",
    "owner-work": "7a6bfb1ae1fc9389b01f8f460ac2f46fef1b0b7d5318a85b2d4cde5e59fcf4f7",
    "read-work": "30e7c8e61f00dfb8983d8c1481b51f576452f81326a991a7b14ee117449b95ea",
}


class TestInstructionBytes:
    OWNER = Principal(user_id="U_OWNER", channel="C1", trust=TrustLevel.OWNER, is_direct_message=False)
    READER = Principal(user_id="U_X", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False)

    def _digest(self, tmp_path: Path, principal: Principal, mode: str, tier: str) -> str:
        profile = write_profile(tmp_path)
        app = Application(profile, FakeSlackClient())
        try:
            ctx = CompositionContext(
                principal=principal, channel_mode=mode, channel="C1", chat_level="normal",
                turn_tier=tier, request_header=True, watch_out_dir="/fixed/watch-out",
                prompt="안녕", thread_ts="1.1", watch_run_id="run-1", delegation=True,
            )
            text = app._composer().compose(ctx)
        finally:
            app.close()
        text = text.replace(str(tmp_path), "<TMP>")
        from slack_cli_agent.prompt import sections

        code_dir = sections._package_dir()
        if code_dir is not None:
            text = text.replace(str(code_dir), "<PKG>")
        assert "workflow_confidence" not in text and "SCA_PLAN_WORKFLOWS" not in text
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @pytest.mark.parametrize(("name", "who", "mode", "tier"), [
        ("owner-chat", "OWNER", "chat", "owner"),
        ("owner-work", "OWNER", "work", "owner"),
        ("read-work", "READER", "work", "read"),
    ])
    def test_ops_assembly_guideline_is_same_as_before_change(
        self, tmp_path: Path, name: str, who: str, mode: str, tier: str
    ) -> None:
        digest = self._digest(tmp_path, getattr(self, who), mode, tier)
        assert digest == GOLDEN[name], f"{name}: {digest}"
