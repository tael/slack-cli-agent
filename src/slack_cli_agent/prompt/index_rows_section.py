"""The section carrying the index rows a message asks about."""

from __future__ import annotations

from .sections import CompositionContext, PromptSection


class KnowledgeRowsSection(PromptSection):
    """The index rows this message asks about. They change every turn, so the
    section sits past the cache boundary or in the request header."""

    def applies_to(self, ctx: CompositionContext) -> bool:
        return True

    def render(self, ctx: CompositionContext) -> str:
        text = ctx._knowledge_or_raise().matching_index_rows(
            ctx.channel_slug, ctx.prompt, chat=ctx.is_chat,
        )
        return f"\n\n{text}" if text else ""
