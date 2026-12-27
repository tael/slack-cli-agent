"""Per-turn effort and model routing, its model fallback, and per-turn Gemini usage."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_support import swap
from test_engine import SETTINGS, gemini_profile, pass_policy, request

from slack_cli_agent.core.pipeline_reply import _per_call_context_tokens
from slack_cli_agent.core.turn_routing import DEFAULT, HARD, SIMPLE, TurnRoute, classify, route_turn
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.runner import EngineRunner

BASE = "gemini-4-hydrogen-medium"
NEON = "gemini-4-neon"
ROUTING = {"enabled": True, "hard_model": NEON}
HARD_TEXT = "아래 장애의 근본 원인을 분석해\n1. 로그\n2. 지표\n3. 코드"


class TestClassify:
    @pytest.mark.parametrize("text", ["고마워!", "심심해 웃겨봐", "1+1 은?", "<@U1> 변화관리란 무엇인가?"])
    def test_short_talk_is_simple(self, text: str) -> None:
        assert classify(text) == SIMPLE

    @pytest.mark.parametrize("text", [
        "응", "진행해", "고마워 이제 배포해줘", "모델 뭐야? 모든채널 정리", "오늘 일정 뭐야", "",
    ])
    def test_approval_action_or_lookup_is_not_simple(self, text: str) -> None:
        assert classify(text) == DEFAULT

    def test_an_attachment_is_not_simple(self) -> None:
        assert classify("이게 뭐야", has_files=True) == DEFAULT

    def test_hard_needs_two_signals(self) -> None:
        assert classify(HARD_TEXT) == HARD
        assert classify("근본 원인이 뭘까") == DEFAULT
        assert classify("가" * 1000) == DEFAULT


class TestRoute:
    def test_off_changes_nothing(self) -> None:
        for config in (None, {}, {"hard_model": NEON}):
            route = route_turn(config, HARD_TEXT, TurnRoute(BASE, "medium"))
            assert (route.model, route.effort, route.fallback_model) == (BASE, "medium", "")

    def test_a_channel_model_is_never_replaced(self) -> None:
        assert route_turn(ROUTING, HARD_TEXT, TurnRoute("x", "medium"), model_pinned=True).model == "x"

    @pytest.mark.parametrize(("text", "expected"), [
        ("고마워", ("model-owner", "low", "")), (HARD_TEXT, (NEON, "medium", "model-owner")),
    ])
    def test_owner_turn_reaches_the_engine_routed(self, text: str, expected: tuple[str, str, str]) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response()])
        swap(pipeline, turn_routing=ROUTING)
        pipeline.handle(make_ctx(user="UOWNER", text=text))
        sent = parts["runner"].calls[0]
        assert (sent.model, sent.effort, sent.fallback_model) == expected


def _handle_twice(pipeline: Any, text: str) -> None:
    for ts in ("1.1", "1.2"):
        pipeline.handle(make_ctx(user="UOWNER", ts=ts, thread_ts="1.1", text=text))


class TestAcrossCalls:
    def test_a_resumed_session_keeps_its_effort(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response(), ok_response()])
        swap(pipeline, turn_routing=ROUTING)
        _handle_twice(pipeline, "고마워")
        assert [(call.resume, call.effort) for call in parts["runner"].calls] == [(False, "low"), (True, "medium")]

    def test_a_hard_turn_is_raised_on_a_resumed_session(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response(), ok_response()])
        swap(pipeline, turn_routing=ROUTING)
        _handle_twice(pipeline, HARD_TEXT)
        assert [(call.resume, call.model) for call in parts["runner"].calls] == [(False, NEON), (True, NEON)]

    def test_a_new_session_retry_runs_on_the_default_model(self) -> None:
        failed = replace(ok_response(), ok=False, body="", failure_reason="is_error", model_asked=NEON)
        pipeline, parts = build_pipeline(responses=[failed, ok_response()])
        swap(pipeline, turn_routing=ROUTING)
        pipeline.handle(make_ctx(user="UOWNER", text=HARD_TEXT))
        assert [(call.model, call.fallback_model) for call in parts["runner"].calls] == [
            (NEON, "model-owner"), ("model-owner", ""),
        ]
        assert parts["audit"].records[-1]["model"] == "model-owner"

    def test_a_rerun_stays_on_the_model_that_answered(self) -> None:
        silent = replace(ok_response(), body="[[침묵]]", model_asked="model-owner")
        pipeline, parts = build_pipeline(responses=[silent, ok_response()])
        swap(pipeline, turn_routing=ROUTING)
        pipeline.handle(make_ctx(user="UOWNER", text=HARD_TEXT))
        assert [call.model for call in parts["runner"].calls] == [NEON, "model-owner"]


def _step(index: int, **step: Any) -> str:
    return json.dumps({"event": "step_update", "step_update": {"step_index": index, "state": "DONE", **step}})


def _call(index: int, fresh: int, cached: int, out: int) -> str:
    return _step(index, step_type="agent_response",
                 usage={"input_tokens": fresh, "output_tokens": out, "cache_read_tokens": cached})


def _result(status: str = "SUCCESS", turns: int = 1, **extra: Any) -> str:
    return json.dumps({"event": "result", "result": {
        "conversation_id": "c1", "status": status, "response": "답" if status == "SUCCESS" else "",
        "num_turns": turns, "duration_seconds": 90.0,
        "usage": {"input_tokens": 90381, "output_tokens": 14751, "cache_read_tokens": 598361}, **extra,
    }})


class TestGeminiTurnUsage:
    def test_resumed_turn_counts_only_its_own_calls(self, tmp_path: Path) -> None:
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        resp = engine.parse("\n".join([_call(7, 2000, 10000, 40), _call(9, 500, 12000, 60), _result(turns=2)]), "", 0)
        assert resp.usage is not None
        assert (resp.usage.input_tokens, resp.usage.cache_read_tokens, resp.usage.output_tokens) == (2500, 22000, 100)
        assert resp.turns == 2
        assert _per_call_context_tokens(resp) == 12500
        assert resp.elapsed_source == "unknown"

    def test_resumed_turn_without_call_usage_is_unknown_not_cumulative(self, tmp_path: Path) -> None:
        resp = GeminiEngine(gemini_profile(tmp_path), SETTINGS).parse(_result(turns=2), "", 0)
        assert resp.usage is None
        assert _per_call_context_tokens(resp) == 0


class _Done:
    def __init__(self, stdout: str, stderr: str = "", returncode: int = 0) -> None:
        self.stdout, self.stderr, self.returncode = stdout, stderr, returncode


class TestHardModelFallback:
    def _run(self, tmp_path: Path, first: _Done) -> tuple[Any, list[str]]:
        models: list[str] = []

        def execute(cmd: list[str], **_: Any) -> _Done:
            models.append(cmd[cmd.index("--model") + 1])
            return first if len(models) == 1 else _Done(_result())

        runner = EngineRunner(SETTINGS, subprocess_runner=execute, environment_policy=pass_policy())
        engine = GeminiEngine(gemini_profile(tmp_path), SETTINGS)
        return runner.run(engine, request(workdir=tmp_path, model=NEON, fallback_model=BASE)), models

    @pytest.mark.parametrize("error", ["model overloaded", "RESOURCE_EXHAUSTED quota reached"])
    def test_failure_before_tools_reruns_on_the_default_model(self, tmp_path: Path, error: str) -> None:
        resp, models = self._run(tmp_path, _Done(_result("ERROR", error=error), returncode=1))
        assert resp.ok and resp.model_asked == BASE
        assert models == [NEON, "gemini-4-hydrogen"]

    def test_no_rerun_after_a_tool_ran(self, tmp_path: Path) -> None:
        tool = _step(1, step_type="tool", tool_name="run_command")
        resp, models = self._run(tmp_path, _Done(f"{tool}\n{_result('ERROR', error='boom')}", returncode=1))
        assert not resp.ok and models == [NEON]

    def test_no_rerun_on_a_lapsed_login(self, tmp_path: Path) -> None:
        failed = _Done(_result("ERROR", error="authentication required. Run 'agy'"), returncode=1)
        assert self._run(tmp_path, failed)[1] == [NEON]
