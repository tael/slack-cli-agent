"""Assembly of the fast ack for the ingress process and its claim directory for both processes."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from ..config.paths import StatePaths
from ..engine.environment import ACCOUNT_PIN_ENV
from .ack_claims import AckClaims
from .fast_ack import FastAck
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


def fast_ack_for(app: Application, spawn: TaskSpawner) -> FastAck | None:
    claims = ack_claims_for(app.settings, app.profile.paths)
    if claims is None:
        return None
    return FastAck(
        timeout_sec=app.settings.fast_ack_timeout_sec, claims=claims,
        ack_target=lambda ctx: app.pipeline().ack_target(ctx), client=app.client, audit=app.audit().record,
        spawn=spawn, environment=lambda: fast_ack_environment(app),
        workdir=app.profile.paths.tmp / "fast-ack",
    )
