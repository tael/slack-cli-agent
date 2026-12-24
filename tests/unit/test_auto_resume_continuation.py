"""An auto-resume turn carries on a planned turn: no plan gate, no planner, no repeated delegation."""

from __future__ import annotations

from types import MethodType, SimpleNamespace
from typing import Any

import pytest

from slack_cli_agent.core.context import AUTO_RESUME_KEY, RequestContext, is_continuation
from slack_cli_agent.core.pipeline_compose import continued
from slack_cli_agent.core.pipeline_env import EngineEnvMixin
from slack_cli_agent.core.pipeline_plan_prestart import PlanStageMixin
from slack_cli_agent.core.pipeline_warm import WarmStageMixin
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
        _route_activation=SimpleNamespace(workflows=False), _plan_refine="", _plan_steps=False, _plan_effort="",
        _plan_prestart_wait=True,
        _short_call_env=lambda routed: {}, _plan_sources=lambda tools, skills: [],
        _main_direct_reads=False, _plan_steps_env=lambda skills: {},
    )
    fake._plan_gate_applies = MethodType(EngineEnvMixin._plan_gate_applies, fake)
    fake._planner_bypassed = MethodType(EngineEnvMixin._planner_bypassed, fake)
    return fake


def _gate_env(ctx: RequestContext, *, resumed: bool = True, **overrides: Any) -> dict[str, str]:
    tools: Any = SimpleNamespace(names=())
    pipeline = _pipeline()
    vars(pipeline).update(overrides)
    return EngineEnvMixin._plan_gate_env(pipeline, "owner", None, tools, (ctx, resumed))


def _composition(**fields: Any) -> CompositionContext:
    principal: Any = SimpleNamespace()
    return CompositionContext(principal=principal, turn_tier="owner", plan_agent=True, **fields)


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


@pytest.mark.parametrize(("resumed", "overrides"), [(False, {}), (True, {"_plan_steps": True})])
def test_continuation_plans_as_usual_on_a_new_session_or_with_a_step_ledger(
    resumed: bool, overrides: dict[str, Any],
) -> None:
    ctx = _ctx({AUTO_RESUME_KEY: STEP})
    assert _gate_env(ctx, resumed=resumed, **overrides).get(PLAN_GATE_ENV) == "3"


def test_note_only_on_a_resumed_continuation_and_the_delegation_lines_stay() -> None:
    plain, step = _composition(), _ctx({AUTO_RESUME_KEY: STEP})
    assert continued(plain, _ctx(), True) is plain
    assert continued(plain, step, False) is plain
    resumed = continued(plain, step, True)
    assert ContinuationSection().applies_to(resumed) and not resumed.plan_agent
    assert FlowSection().applies_to(resumed)
    assert not ContinuationSection().applies_to(plain)


@pytest.mark.parametrize(("resume", "expected"), [(False, "3"), (True, None)])
def test_retry_on_a_new_session_gets_the_plan_gate_back(resume: bool, expected: str | None) -> None:
    pipeline = _pipeline()
    pipeline._composer = SimpleNamespace()
    pipeline._plan_gate_env = MethodType(EngineEnvMixin._plan_gate_env, pipeline)
    turn: Any = SimpleNamespace(
        request=SimpleNamespace(engine_env={}), decision=SimpleNamespace(resume=resume),
        ctx=_ctx({AUTO_RESUME_KEY: STEP}), tier="owner", config=None, tools=SimpleNamespace(names=()),
    )
    assert WarmStageMixin._engine_env_with_guidance(pipeline, turn).get(PLAN_GATE_ENV) == expected


@pytest.mark.parametrize("needle", ["planner 를 부르지", "다시 시작하지 않고", "하나도 빠뜨리지", "되풀이하지 않는다"])
def test_continuation_note_carries_results_and_remaining_work(needle: str) -> None:
    assert needle in CONTINUATION_NOTE
