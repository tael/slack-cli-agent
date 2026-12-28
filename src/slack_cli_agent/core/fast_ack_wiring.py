"""Assembly of the fast ack for the ingress process and its claim directory for both processes."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import TYPE_CHECKING

from ..config.paths import StatePaths
from ..engine.environment import ACCOUNT_PIN_ENV
from .ack_claims import AckClaims
from .chat_call import is_chat_message
from .context import RequestContext
from .fast_ack import FastAck, is_short_request
from .pipeline_ack import AckTarget
from .spawn import TaskSpawner

if TYPE_CHECKING:
    from ..config.settings import RuntimeSettings
    from .application import Application


def ack_claims_for(settings: RuntimeSettings, paths: StatePaths) -> AckClaims | None:
    """The claim directory when fast_ack is on; None leaves every ack path as it was."""
    return AckClaims(paths.ack_claims) if settings.fast_ack else None


def fast_ack_environment(app: Application) -> dict[str, str]:
    """The helper process env, on the account the main run would start on rather than the shared file's."""
    account = app.engine_invoker.turn_account()
    source = {**os.environ, ACCOUNT_PIN_ENV: account} if account else os.environ
    return app.engine.environment_policy().build(source)


def skip_short_requests(
    min_chars: int, ack_target: Callable[[RequestContext], AckTarget | None],
) -> Callable[[RequestContext], AckTarget | None]:
    """ack_target that yields None for a short request, so FastAck starts no model call for it."""

    def target(ctx: RequestContext) -> AckTarget | None:
        return None if is_short_request(ctx.text, min_chars) else ack_target(ctx)

    return target


def skip_chat_messages(
    ack_target: Callable[[RequestContext], AckTarget | None],
) -> Callable[[RequestContext], AckTarget | None]:
    """ack_target that yields None for a message the chat call answers, so the answer is the only post."""
    return lambda ctx: None if is_chat_message(ctx) else ack_target(ctx)


def fast_ack_for(app: Application, spawn: TaskSpawner) -> FastAck | None:
    claims = ack_claims_for(app.settings, app.profile.paths)
    if claims is None:
        return None

    def usual(ctx: RequestContext) -> AckTarget | None:
        return app.pipeline().ack_target(ctx)

    ack_target = skip_chat_messages(usual) if app.settings.chat_fast_path else usual
    return FastAck(
        timeout_sec=app.settings.fast_ack_timeout_sec, claims=claims,
        ack_target=skip_short_requests(app.settings.fast_ack_min_chars, ack_target),
        client=app.client, audit=app.audit().record,
        spawn=spawn, environment=lambda: fast_ack_environment(app),
        workdir=app.profile.paths.tmp / "fast-ack",
    )
