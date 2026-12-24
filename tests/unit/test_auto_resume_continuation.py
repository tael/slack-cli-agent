"""An auto-resume turn carries on an earlier turn: no new plan, no repeated delegation."""

from __future__ import annotations

from types import MethodType, SimpleNamespace
from typing import Any

import pytest

from slack_cli_agent.core.context import AUTO_RESUME_KEY, RequestContext, is_continuation
from slack_cli_agent.core.pipeline_compose import continued
from slack_cli_agent.core.pipeline_env import EngineEnvMixin
from slack_cli_agent.core.pipeline_warm import WarmStageMixin
from slack_cli_agent.guard.short_call import SHORT_CALL_ENV
from slack_cli_agent.prompt.flow_sections import CONTINUATION_NOTE, ContinuationSection, FlowSection
from slack_cli_agent.prompt.sections import CompositionContext

SHORT = {SHORT_CALL_ENV: "1"}
STEP = {"n": 1, "origin_ts": "1.0", "origin_start": 1.0}


def _ctx(extra: dict[str, Any] | None = None) -> RequestContext:
    return RequestContext(channel="C1", user="U1", ts="1.000001", thread_ts="1.0", text="이어서", extra=extra or {})


def _pipeline() -> Any:
    fake = SimpleNamespace(
        _engine=SimpleNamespace(has_subagents=lambda: True), _plan_flow_on=lambda tier, config: True,
        _short_call_env=lambda routed: dict(SHORT),
    )
    fake._flow_env = MethodType(EngineEnvMixin._flow_env, fake)
    return fake


def _flow_env(ctx: RequestContext, *, resumed: bool = True) -> dict[str, str]:
    tools: Any = SimpleNamespace(names=(), can_delegate=True)
    return _pipeline()._flow_env("owner", None, tools, (ctx, resumed))


def _composition(**fields: Any) -> CompositionContext:
    principal: Any = SimpleNamespace()
    return CompositionContext(principal=principal, turn_tier="owner", **fields)


def test_continuation_flag_follows_the_resume_step() -> None:
    assert is_continuation(_ctx({AUTO_RESUME_KEY: STEP}))
    assert not is_continuation(_ctx())
    assert not is_continuation(_ctx({"other": 1}))


def test_a_resumed_continuation_is_never_a_short_call() -> None:
    step = _ctx({AUTO_RESUME_KEY: STEP})
    assert _flow_env(_ctx()) == SHORT
    assert _flow_env(step) == {}
    assert _flow_env(step, resumed=False) == SHORT


def test_note_only_on_a_resumed_continuation_and_the_delegation_lines_stay() -> None:
    plain, step = _composition(), _ctx({AUTO_RESUME_KEY: STEP})
    assert continued(plain, _ctx(), True) is plain
    assert continued(plain, step, False) is plain
    resumed = continued(plain, step, True)
    assert ContinuationSection().applies_to(resumed)
    assert FlowSection().applies_to(resumed)
    assert not ContinuationSection().applies_to(plain)


@pytest.mark.parametrize("resume", [False, True])
def test_retry_on_a_new_session_gets_the_flow_env_back(resume: bool) -> None:
    pipeline = _pipeline()
    pipeline._composer = SimpleNamespace()
    turn: Any = SimpleNamespace(
        request=SimpleNamespace(engine_env={}), decision=SimpleNamespace(resume=resume),
        ctx=_ctx({AUTO_RESUME_KEY: STEP}), tier="owner", config=None,
        tools=SimpleNamespace(names=(), can_delegate=True),
    )
    assert WarmStageMixin._turn_engine_env(pipeline, turn) == ({} if resume else SHORT)


@pytest.mark.parametrize("needle", ["계획을 새로 세우지", "다시 시작하지 않고", "하나도 빠뜨리지", "되풀이하지 않는다"])
def test_continuation_note_carries_results_and_remaining_work(needle: str) -> None:
    assert needle in CONTINUATION_NOTE
