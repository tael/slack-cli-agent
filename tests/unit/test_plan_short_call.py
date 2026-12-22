"""A bare call or greeting skips the planner and the repeat-lookup block."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from slack_cli_agent.core.pipeline_env import EngineEnvMixin
from slack_cli_agent.core.pipeline_plan_prestart import PlanStageMixin
from slack_cli_agent.guard import plan_short, plan_start
from slack_cli_agent.guard.finish_checks import Turn, gave_up, unable_unlooked

NAMES = ("신지",)
ANSWER = "확인 못 함. 이 효과 측정부터 할지, 다른 일을 먼저 할지 말해 주면 됨."


@pytest.mark.parametrize("text", ["신지", "안녕?", "hi", "<@U1> 신지!", "안녕하세요.", "Hello"])
def test_bare_call_or_greeting(text: str) -> None:
    assert plan_short.is_call_only(text, NAMES)


@pytest.mark.parametrize("text", ["신지 로그 봐줘", "느려", "안녕 신지", "", "<@U1>", "?"])
def test_anything_else_keeps_the_planner(text: str) -> None:
    assert not plan_short.is_call_only(text, NAMES)


def test_start_records_short_without_planner(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(plan_start.PLAN_GATE_ENV, "1")
    monkeypatch.setenv(plan_start.AGENT_DELEGATION_ENV, "1")
    monkeypatch.setenv(plan_short.SHORT_CALL_ENV, "1")
    transcript = str(tmp_path / "t.jsonl")
    assert plan_start.start({"transcript_path": transcript, "prompt": "신지"}) == "short"
    plan = json.loads(plan_start.plan_path(transcript).read_text(encoding="utf-8"))
    assert (plan["status"], plan["type"], plan["branches"]) == ("ok", "short", [])


@pytest.mark.parametrize("rule", [gave_up, unable_unlooked])
def test_repeat_lookup_block_only_off_for_short_call(rule) -> None:
    normal = Turn(answer=ANSWER)
    assert rule(Turn(answer=ANSWER, short_call=True)) is None
    if rule is unable_unlooked:
        assert rule(normal)


@pytest.mark.parametrize(("awaiting", "expected"), [(False, True), (True, False)])
def test_pipeline_keeps_planner_while_awaiting_reply(awaiting: bool, expected: bool) -> None:
    pipeline: Any = SimpleNamespace(_call_names=NAMES, _awaiting=SimpleNamespace(is_awaiting=lambda *_: awaiting))
    ctx: Any = SimpleNamespace(text="신지", files=(), channel="D1", thread_ts="1.0")
    assert EngineEnvMixin._is_short_call(pipeline, ctx) is expected


@pytest.mark.parametrize(("flag", "expected"), [({}, True), ({plan_short.SHORT_CALL_ENV: "1"}, False)])
def test_prestart_skipped_for_short_call(flag: dict[str, str], expected: bool) -> None:
    pipeline: Any = SimpleNamespace(_plan_prestart=True, _engine=SimpleNamespace(serving_name=lambda: "claude"))
    env = {plan_start.PLAN_GATE_ENV: "1", plan_start.AGENT_DELEGATION_ENV: "1", **flag}
    assert PlanStageMixin._plan_prestart_applies(pipeline, env) is expected
