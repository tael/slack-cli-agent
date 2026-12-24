"""Finish review of a codex turn: rollout items to a Turn, one rework, fail open."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_support import swap

from slack_cli_agent.core.pipeline_finish_review import CodexReviewSource
from slack_cli_agent.engine.codex_rollout import rollout_items
from slack_cli_agent.engine.transcript import CodexTranscriptReader
from slack_cli_agent.guard import codex_finish_review as review

pytestmark = pytest.mark.usefixtures("quality_rules_block")

OFFER = "로그를 봤다.\n원하시면 나머지도 이어서 확인해 볼게요"
CLEAN = "로그 두 건을 확인했고 원인은 설정 누락이다."
ENV = {"SCA_FINISH_VERIFY": "0", "TURN_TIER": "owner", "SCA_FINISH_QUALITY_MODE": "block"}


def _exec(call_id: str, script: str, output: str) -> list[dict[str, Any]]:
    return [
        {"type": "custom_tool_call", "name": "exec", "call_id": call_id, "input": script},
        {"type": "custom_tool_call_output", "call_id": call_id, "output": [{"type": "input_text", "text": output}]},
    ]


ITEMS = _exec("c1", 'const r = await tools.exec_command({cmd:"ls /tmp", workdir:"/w"});', "a b")


class _Rework:
    def __init__(self, *answers: str | None) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str | None:
        self.prompts.append(prompt)
        return self.answers.pop(0)


def _run(answer: str, rework: Any, load: Any = None, **kwargs: Any) -> review.FinishReviewOutcome:
    return review.review_codex_turn(
        load_items=load or (lambda: ITEMS), answer=answer, user_prompt="질문", env=ENV, rework=rework, **kwargs,
    )


def test_tool_calls_are_named_like_claude_tools() -> None:
    items = [
        *_exec("c1", 'await tools.exec_command({cmd:"git status", workdir:"/w"})', "clean"),
        *_exec("c2", "await tools.mcp__slack_readonly__conversations_replies({channel:'C1'})", "msgs"),
        {"type": "function_call", "name": "list_threads", "namespace": "mcp__codex_app",
         "call_id": "c3", "arguments": '{"limit": 3}'},
        {"type": "function_call_output", "call_id": "c3", "output": "ok"},
    ]

    calls = review.codex_tool_calls(items)

    assert [c.name for c in calls] == [
        "Bash", "mcp__slack_readonly__conversations_replies", "mcp__codex_app__list_threads",
    ]
    assert calls[0].input == {"command": "git status"}
    assert [c.result for c in calls] == ["clean", "msgs", "ok"]


def test_clean_answer_passes_without_rework() -> None:
    rework = _Rework()

    outcome = _run(CLEAN, rework)

    assert (outcome.verdict, outcome.answer, outcome.reworked) == (review.VERDICT_PASS, CLEAN, False)
    assert rework.prompts == []
    assert outcome.blocks == 0


def test_block_resumes_once_and_the_reworked_answer_passes() -> None:
    rework = _Rework(CLEAN)

    outcome = _run(OFFER, rework)

    assert outcome.verdict == review.VERDICT_REWORKED_PASS
    assert (outcome.answer, outcome.reworked, outcome.blocks) == (CLEAN, True, 1)
    assert "offer" in outcome.findings
    assert len(rework.prompts) == 1 and "마무리 점검" in rework.prompts[0]


def test_still_blocked_after_rework_ships_the_reworked_draft_without_a_second_rework() -> None:
    again = "다시 봤다.\n원하시면 마저 확인해 볼게요"
    rework = _Rework(again, CLEAN)

    outcome = _run(OFFER, rework)

    assert outcome.verdict == review.VERDICT_REWORKED_BLOCKED
    assert outcome.answer == again
    assert "offer" in outcome.final_findings
    assert len(rework.prompts) == 1


def test_load_error_releases_the_answer() -> None:
    def broken() -> list[dict[str, Any]]:
        raise OSError("rollout unreadable")

    rework = _Rework()
    outcome = _run(OFFER, rework, load=broken)

    assert (outcome.verdict, outcome.answer) == (review.VERDICT_ERROR, OFFER)
    assert "OSError" in outcome.error and rework.prompts == []


def test_missing_rollout_is_not_judged() -> None:
    outcome = _run(OFFER, _Rework(), load=lambda: None)

    assert (outcome.verdict, outcome.answer) == (review.VERDICT_NO_TRANSCRIPT, OFFER)


@pytest.mark.parametrize("failure", ["empty", "raises"])
def test_failed_rework_keeps_the_first_answer(failure: str) -> None:
    def rework(prompt: str) -> str | None:
        if failure == "raises":
            raise RuntimeError("codex exit 1")
        return None

    outcome = _run(OFFER, rework)

    assert (outcome.verdict, outcome.answer, outcome.reworked) == (review.VERDICT_REWORK_FAILED, OFFER, False)
    assert outcome.findings


def test_deadline_too_close_releases_instead_of_blocking() -> None:
    rework = _Rework(CLEAN)

    outcome = _run(OFFER, rework, seconds_left=10.0)

    assert (outcome.verdict, outcome.answer) == (review.VERDICT_RELEASED, OFFER)
    assert rework.prompts == []


def test_rollout_items_keep_only_this_turns_response_items(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions" / "2026" / "12" / "16"
    sessions.mkdir(parents=True)
    rows = [
        '{"timestamp":"2026-12-16T01:00:00.000Z","type":"response_item","payload":{"type":"message","role":"user"}}',
        '{"timestamp":"2026-12-16T02:00:01.000Z","type":"turn_context","payload":{"model":"m"}}',
        '{"timestamp":"2026-12-16T02:00:02.000Z","type":"response_item","payload":{"type":"custom_tool_call","name":"exec"}}',
    ]
    (sessions / "rollout-2026-12-16T01-00-00-s9.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")
    reader = CodexTranscriptReader(workdir=tmp_path, codex_home=tmp_path)
    since = 1797386400.0

    assert [i["type"] for i in rollout_items(reader, "s9", since) or []] == ["custom_tool_call"]
    assert rollout_items(reader, "missing", since) is None


class TestPipeline:
    def _pipeline(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, responses: list[Any], items: Any = ITEMS):
        monkeypatch.setenv("SCA_FINISH_VERIFY", "0")
        pipeline, deps = build_pipeline(responses=responses, tmp_path=tmp_path)
        source = CodexReviewSource(items=lambda *args: items, timeout_sec=900.0, state_dir=Path("/s"))
        swap(pipeline, codex_review=source)
        return pipeline, deps

    @staticmethod
    def _codex(body: str, session_id: str = "thread-1") -> Any:
        return replace(ok_response(body, session_id), engine="codex")

    def test_blocked_codex_answer_is_reworked_and_audited(self, tmp_path, monkeypatch) -> None:
        pipeline, deps = self._pipeline(tmp_path, monkeypatch, [self._codex(OFFER), self._codex(CLEAN)])

        pipeline.handle(make_ctx(user="UOWNER"))

        runner = deps["runner"]
        assert len(runner.calls) == 2
        assert runner.calls[1].resume is True and runner.calls[1].session_id == "thread-1"
        assert "마무리 점검" in runner.calls[1].prompt
        assert CLEAN in deps["publisher"].posted[0]["text"]
        incident = next(i for i in deps["audit"].incidents if i["kind"] == "finish_review_codex")
        assert (incident["verdict"], incident["reworked"]) == ("reworked_pass", True)
        assert "offer" in incident["findings"]
        row = deps["audit"].records[-1]
        assert row["usage"]["input_tokens"] == 20

    def test_claude_turn_is_left_alone(self, tmp_path, monkeypatch) -> None:
        pipeline, deps = self._pipeline(tmp_path, monkeypatch, [replace(ok_response(OFFER), engine="claude")])

        pipeline.handle(make_ctx(user="UOWNER"))

        assert len(deps["runner"].calls) == 1
        assert not [i for i in deps["audit"].incidents if i["kind"] == "finish_review_codex"]

    def test_failed_rework_posts_the_first_answer(self, tmp_path, monkeypatch) -> None:
        failed = replace(self._codex(""), ok=False, failure_reason="nonzero_exit")
        pipeline, deps = self._pipeline(tmp_path, monkeypatch, [self._codex(OFFER), failed])

        pipeline.handle(make_ctx(user="UOWNER"))

        assert OFFER.split("\n")[0] in deps["publisher"].posted[0]["text"]
        incident = next(i for i in deps["audit"].incidents if i["kind"] == "finish_review_codex")
        assert incident["verdict"] == "rework_failed"
