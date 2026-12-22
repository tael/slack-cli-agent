"""An auto-resume turn carries on a planned turn: no plan gate, no planner, no repeated delegation."""

from __future__ import annotations

from types import MethodType, SimpleNamespace
from typing import Any

import pytest

from slack_cli_agent.core.context import AUTO_RESUME_KEY, RequestContext, is_continuation
from slack_cli_agent.core.pipeline_env import EngineEnvMixin
from slack_cli_agent.core.pipeline_plan_prestart import PlanStageMixin
from slack_cli_agent.guard.pretool.plan_gate import PLAN_GATE_ENV
from slack_cli_agent.prompt.flow_sections import CONTINUATION_NOTE, ContinuationSection, FlowSection
from slack_cli_agent.prompt.sections import CompositionContext

STEP = {"n": 1, "origin_ts": "1.0", "origin_start": 1.0}


def _ctx(extra: dict[str, Any] | None = None) -> RequestContext:
    return RequestContext(channel="C1", user="U1", ts="1.000001", thread_ts="1.0", text="이어서", extra=extra or {})


def _pipeline() -> Any:
    fake = SimpleNamespace(
        _plan_gate_responses=3, _can_delegate=lambda tools: True, _plan_flow_on=lambda tier, config: True,
        _plan_skills_dir=None, _plan_workflows={}, _plan_intake=False, _lite_open=False, _lite_env={},
        _route_activation=SimpleNamespace(workflows=False), _plan_refine="", _plan_steps=False,
        _short_call_env=lambda routed: {}, _plan_sources=lambda tools, skills: [],
    )
    fake._plan_gate_applies = MethodType(EngineEnvMixin._plan_gate_applies, fake)
    return fake


def _gate_env(ctx: RequestContext) -> dict[str, str]:
    tools: Any = SimpleNamespace(names=())
    return EngineEnvMixin._plan_gate_env(_pipeline(), "owner", None, tools, (ctx, True))


def test_continuation_flag_follows_the_resume_step() -> None:
    assert is_continuation(_ctx({AUTO_RESUME_KEY: STEP}))
    assert not is_continuation(_ctx())
    assert not is_continuation(_ctx({"other": 1}))


def test_continuation_gets_no_plan_gate_so_no_planner_prestart() -> None:
    assert _gate_env(_ctx()).get(PLAN_GATE_ENV) == "3"
    env = _gate_env(_ctx({AUTO_RESUME_KEY: STEP}))
    assert env == {}
    stage: Any = SimpleNamespace(_plan_prestart=True, _engine=SimpleNamespace(serving_name=lambda: "claude"))
    assert not PlanStageMixin._plan_prestart_applies(stage, env)


def test_continuation_note_replaces_the_flow_note() -> None:
    principal: Any = SimpleNamespace()
    plain = CompositionContext(principal=principal, turn_tier="owner")
    resumed = CompositionContext(principal=principal, turn_tier="owner", continuation=True)
    assert FlowSection().applies_to(plain) and not ContinuationSection().applies_to(plain)
    assert not FlowSection().applies_to(resumed) and ContinuationSection().applies_to(resumed)


@pytest.mark.parametrize("needle", ["planner 를 부르지", "다시 시작하지 않고", "하나도 빠뜨리지", "최종 답 하나"])
def test_continuation_note_carries_results_and_remaining_work(needle: str) -> None:
    assert needle in CONTINUATION_NOTE
