"""Composes one turn's system prompt, its user-prompt header and the knowledge text."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from ..prompt.composer import PromptComposer
from ..prompt.sections import CompositionContext
from .context import RequestContext, is_continuation
from .pipeline_ports import MovedKnowledgeComposer, RequestHeaderComposer


def compose_turn_prompt(
    composer: PromptComposer, ctx: CompositionContext, retrieval_audit: Mapping[str, Any],
) -> tuple[str, dict[str, Any], str, str]:
    """System prompt, its budget report, the user-prompt header, and the
    knowledge text the prompt carried (for the Stop hook's verify,
    EngineRequest.review_knowledge; "" from a composer whose report has
    none).

    The header carries the per-request values (thread coordinates, watch
    run id, attachments) when the composer can build one. It goes on the
    user prompt of every turn, resumed or not: claude --resume ignores
    --append-system-prompt, so these values in the system prompt stay
    the first turn's, and they make every new thread's prompt prefix
    differ for the prompt cache. A composer without
    request_header (a test double, a plugin) keeps them in the system
    prompt as before and the header is "".

    The knowledge documents only this channel has leave the system prompt
    too, so every channel shares one. They ride the header of the turn
    that opens a session (ctx.session_header; every turn on an engine that
    resends the system prompt on resume, as the system prompt did), and the
    text the Stop hook verifies against keeps them on every turn.
    """
    text, report = composer.compose_with_report(ctx)
    header = ""
    knowledge = report.knowledge_text
    if isinstance(composer, RequestHeaderComposer):
        header = composer.request_header(ctx)
    if isinstance(composer, RequestHeaderComposer) and isinstance(composer, MovedKnowledgeComposer):
        knowledge = "\n\n".join(part for part in (knowledge, composer.moved_knowledge(ctx)) if part)
    return text, {**report.as_audit_dict(), **retrieval_audit}, header, knowledge


def continued(composition: CompositionContext, ctx: RequestContext, resumed: bool) -> CompositionContext:
    """An auto-resume turn on its own session is told to go on, not to plan again."""
    if not (resumed and is_continuation(ctx)):
        return composition
    return replace(composition, continuation=True, plan_agent=False)
