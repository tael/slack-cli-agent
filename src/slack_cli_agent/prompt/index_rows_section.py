"""Sections carrying the knowledge that follows one message."""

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


class MatchedKnowledgeSection(PromptSection):
    """The `when:` documents this message matched, for a resumed turn: its header
    skips the opening sections, which otherwise carry them."""

    def applies_to(self, ctx: CompositionContext) -> bool:
        return ctx.request_header and not ctx.session_header

    def render(self, ctx: CompositionContext) -> str:
        text = ctx._knowledge_or_raise().matched_text(
            ctx.channel_slug, ctx.prompt, chat=ctx.is_chat,
        )
        return f"\n\n{text}" if text else ""
