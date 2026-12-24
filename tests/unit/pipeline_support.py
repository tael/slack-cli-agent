"""Replaces a part of a built pipeline, for tests that need one the builders cannot pass in."""

from __future__ import annotations

from typing import Any

from slack_cli_agent.core.origin_probe import OriginCheck
from slack_cli_agent.core.pipeline import RequestPipeline
from slack_cli_agent.core.pipeline_ack import IntakeAckStage
from slack_cli_agent.core.pipeline_after_post import AfterPost
from slack_cli_agent.core.pipeline_env import EngineEnv
from slack_cli_agent.core.pipeline_finish import FinishOutcomes
from slack_cli_agent.core.pipeline_finish_review import FinishReview
from slack_cli_agent.core.pipeline_flow import TurnFlow
from slack_cli_agent.core.pipeline_footer import TurnInspector
from slack_cli_agent.core.pipeline_greeting import GreetingStage
from slack_cli_agent.core.pipeline_prompt import UserPrompt
from slack_cli_agent.core.pipeline_publish import PublishStage
from slack_cli_agent.core.pipeline_record import TurnRecorder
from slack_cli_agent.core.pipeline_reply import ReplyStage
from slack_cli_agent.core.pipeline_retrieval import ExcerptStage
from slack_cli_agent.core.pipeline_warm import WarmStage
from slack_cli_agent.core.pipeline_watch import WatchFollowUp
from slack_cli_agent.core.present_people import PresentPeople
from slack_cli_agent.core.turn_basis import TurnBasisResolver
from slack_cli_agent.core.turn_composition import TurnComposition

STAGES = (
    AfterPost, EngineEnv, ExcerptStage, FinishOutcomes, FinishReview, GreetingStage, IntakeAckStage, OriginCheck,
    PresentPeople, PublishStage, ReplyStage, TurnBasisResolver, TurnComposition, TurnFlow, TurnInspector,
    TurnRecorder, UserPrompt, WarmStage, WatchFollowUp,
)


def swap(pipeline: RequestPipeline, **parts: Any) -> None:
    """Sets `_<name>` on the pipeline and on every stage that holds it.

    A write to the pipeline alone leaves the stages on the old part, and the
    test then passes without having tested anything.
    """
    owners = [pipeline, *(value for value in vars(pipeline).values() if isinstance(value, STAGES))]
    for name, part in parts.items():
        holders = [owner for owner in owners if f"_{name}" in vars(owner)]
        assert holders, f"no stage holds _{name}"
        for owner in holders:
            setattr(owner, f"_{name}", part)


class _AgentToolPolicy:
    def tool_list_for(self, *_args: Any, **_kwargs: Any) -> tuple[str, ...]:
        return ("Read", "Agent")

    def lookups_for(self, *_args: Any, **_kwargs: Any) -> tuple[str, ...]:
        return ()


def let_delegate(pipeline: RequestPipeline) -> None:
    """Gives the turn the Agent tool and an engine that has subagents."""
    base: Any = type(pipeline._engine)
    engine = type("DelegatingEngine", (base,), {"subagents": True})()
    swap(pipeline, engine=engine, tool_policy=_AgentToolPolicy())
