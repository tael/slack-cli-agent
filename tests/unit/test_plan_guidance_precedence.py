"""Conditional guidance (`when:` documents) outranks the planner's expected output."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, ClassVar

import pytest
from test_plan_intake_v2 import V2_BRANCH, V2_SHORT

from slack_cli_agent.core import plan_prestart
from slack_cli_agent.guard import finish_hook as fh
from slack_cli_agent.guard import finish_review as fr
from slack_cli_agent.guard import plan_agent
from slack_cli_agent.guard import plan_start as ps
from slack_cli_agent.guard.pretool import plan_gate as pg
from slack_cli_agent.prompt.knowledge import KnowledgeLoader, form_excerpt

GUIDE = [{"name": "가짜형식", "form": "결론 / 근거 / 다음 할 일"}]
FAKE_DOC = (
    "<!-- when: 가짜낱말 -->\n# 가짜 지침\n\n## 범위\n- 범위 문장\n\n## 답 형식\n- 결론\n- 근거\n- 다음 할 일\n\n"
    "## 금지\n- 금지 문장\n"
)


@pytest.fixture
def guided(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(plan_agent.GUIDANCE_ENV, json.dumps(GUIDE, ensure_ascii=False))


@pytest.fixture
def unguided(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(plan_agent.GUIDANCE_ENV, raising=False)


class TestLoader:
    def _loader(self, tmp_path: Path) -> KnowledgeLoader:
        knowledge = tmp_path / "knowledge"
        knowledge.mkdir()
        (knowledge / "_가짜형식.md").write_text(FAKE_DOC, encoding="utf-8")
        (knowledge / "_고정.md").write_text("# 고정\n항상 싣는다\n", encoding="utf-8")
        return KnowledgeLoader(tmp_path / "PERSONA.md", knowledge)

    def test_picked_document_gives_its_answer_form_section(self, tmp_path: Path) -> None:
        picked = self._loader(tmp_path).guidance("", "가짜낱말 요청")
        assert picked == (("가짜형식", "결론 / 근거 / 다음 할 일"),)

    def test_unmatched_and_fixed_documents_give_nothing(self, tmp_path: Path) -> None:
        assert self._loader(tmp_path).guidance("", "무관한 요청") == ()

    def test_excerpt_falls_back_to_the_opening_lines(self) -> None:
        assert form_excerpt("<!-- when: a -->\n# 제목\n첫 줄\n둘째 줄") == "첫 줄 / 둘째 줄"


class TestPlannerInput:
    def _saved(self, tmp_path: Path) -> str:
        transcript = str(tmp_path / "t.jsonl")
        ps.prompt_path(transcript).write_text("원인 분석해줘", encoding="utf-8")
        return transcript

    def test_guidance_block_follows_the_request(self, tmp_path: Path, guided: None) -> None:
        found = plan_agent.planner_input(self._saved(tmp_path))
        assert found is not None
        assert found.request == "원인 분석해줘"
        assert found.prompt.startswith("원인 분석해줘")
        assert plan_agent.GUIDANCE_HEAD in found.prompt and "- 가짜형식 : 결론 / 근거 / 다음 할 일" in found.prompt

    def test_no_guidance_leaves_the_prompt_as_it_was(self, tmp_path: Path, unguided: None) -> None:
        found = plan_agent.planner_input(self._saved(tmp_path))
        assert found is not None and found.prompt == "원인 분석해줘"

    def test_prestart_prompt_carries_the_same_block(self, guided: None) -> None:
        env = {plan_agent.GUIDANCE_ENV: json.dumps(GUIDE, ensure_ascii=False)}
        text, _ = plan_prestart.planner_call(env, "요청", "")
        assert plan_agent.GUIDANCE_HEAD in text

    def test_planner_rule_is_general(self) -> None:
        text = plan_agent.agent_prompt(intake=True, intake_version=2)
        assert plan_agent.GUIDANCE_HEAD in text and "그대로 옮긴다" in text
        assert "RCA" not in plan_agent.GUIDANCE_RULE
        assert plan_agent.GUIDANCE_HEAD not in plan_agent.agent_prompt()


class TestRender:
    def test_priority_line_precedes_expected_output(self, guided: None) -> None:
        text = pg.render(V2_BRANCH, intake=True)
        assert "[지침 우선] 가짜형식 의 답 형식·단계가 아래 기대 결과보다 우선한다" in text
        assert text.index("[지침 우선]") < text.index("기대 결과 :")

    def test_compact_has_the_priority_line(self, guided: None) -> None:
        text = pg.render_compact(V2_SHORT)
        assert text.index("[지침 우선]") < text.index("기대 결과 :")

    def test_without_guidance_no_priority_line(self, unguided: None) -> None:
        assert "[지침 우선]" not in pg.render(V2_BRANCH, intake=True)
        assert "[지침 우선]" not in pg.render_compact(V2_SHORT)

    def test_expected_output_is_the_default(self) -> None:
        assert "그것이 우선이고 기대 결과는 기본값이다" in pg.INJECT_OUTPUT
        assert "지침이 요구한 항목은 제외" in pg.OUTPUT_DROP

    def test_block_reminder_names_the_guidance(self) -> None:
        spec = {"form": "목록", "items": ["a"], "guidance": ["가짜형식"]}
        text = pg.output_reminder(spec)
        assert "[지침 우선] 가짜형식 의 답 형식·단계가 기대 결과보다 우선한다" in text
        assert "[지침 우선]" not in pg.output_reminder({"form": "목록", "items": ["a"]})


class TestJudge:
    def _prompt(self, spec: dict[str, Any]) -> str:
        calls: list[dict[str, Any]] = []

        def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(kwargs)
            out: dict[str, list[str]] = {"missing_items": [], "unconfirmed_items": [], "extra": [], "undisclosed": []}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"structured_output": out}), stderr="")

        fr.OutputCheckJudge(runner=run, executable="claude", env={})(spec, "답")
        return calls[0]["input"]

    def test_guidance_goes_to_the_judge(self) -> None:
        spec = {"form": "목록", "items": ["a"], "guesses": [], "guidance_detail": GUIDE}
        prompt = self._prompt(spec)
        assert "[적용 지침]\n- 가짜형식: 결론 / 근거 / 다음 할 일" in prompt
        assert "지침이 요구한 항목·형식·단계는 [기대 결과] 와 달라도 위반이 아니다" in prompt

    def test_no_guidance_section_without_guidance(self) -> None:
        assert "[적용 지침]\n" not in self._prompt({"form": "목록", "items": ["a"], "guesses": []})

    def test_turn_guidance_reads_the_env(self) -> None:
        assert pg.turn_guidance({pg.GUIDANCE_ENV: json.dumps(GUIDE, ensure_ascii=False)}) == GUIDE
        assert pg.turn_guidance({pg.GUIDANCE_ENV: "{bad"}) == []
        assert pg.turn_guidance({}) == []


class TestStopHook:
    SPEC: ClassVar[dict[str, Any]] = {"form": "한두줄", "items": ["a"], "guesses": []}
    ANSWER = "- 결론\n- 근거\n- 다음 할 일"

    class _Judge:
        status = "ok"
        elapsed = 0.0

        def __call__(self, spec: Any, answer: str) -> None:
            return None

    def test_with_guidance_marks_the_spec(self, guided: None) -> None:
        spec = fh._with_guidance(dict(self.SPEC))
        assert spec is not None and spec["guidance"] == ["가짜형식"]

    def test_without_guidance_spec_is_unchanged(self, unguided: None) -> None:
        assert fh._with_guidance(dict(self.SPEC)) == self.SPEC

    def _outcome(self, tmp_path: Path, spec: dict[str, Any]) -> fr.PlanCheckOutcome:
        return fh._judge_and_record(
            spec=spec, answer=self.ANSWER, transcript_path=str(tmp_path / "t.jsonl"), state_dir=None, model="haiku",
            session_id="s", mode="block", injected=True, block_count=0, judge=self._Judge(),
        )

    def test_guidance_form_is_not_a_plan_output_violation(self, tmp_path: Path) -> None:
        assert self._outcome(tmp_path, {**self.SPEC, "guidance": ["가짜형식"]}).reason is None

    def test_plan_form_still_blocks_without_guidance(self, tmp_path: Path) -> None:
        assert self._outcome(tmp_path, dict(self.SPEC)).reason is not None
