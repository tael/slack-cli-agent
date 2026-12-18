"""Narrowing helper for tests that read fields off a possibly absent request context."""

from __future__ import annotations

from slack_cli_agent.core.context import RequestContext


def required_context(ctx: RequestContext | None) -> RequestContext:
    assert ctx is not None
    return ctx
