"""Assembly of the greeting call from the profile's persona, account and engine."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .errors import ConfigError
from .fast_ack_wiring import fast_ack_environment
from .greeting import GreetingCall

if TYPE_CHECKING:
    from .application import Application


def greeting_call_for(app: Application) -> GreetingCall | None:
    """None when settings.greeting_fast_path is off."""
    if not app.settings.greeting_fast_path:
        return None

    def binary() -> Path | None:
        try:
            return getattr(getattr(app.engine, "spec", None), "binary", None)
        except ConfigError:
            return None

    paths = app.profile.paths
    return GreetingCall(
        persona=paths.persona / "PERSONA.md", workdir=paths.tmp / "greeting",
        environment=lambda: fast_ack_environment(app), serving=lambda: app.engine.serving_name(), binary=binary,
        prewarm=bool(app.profile.owner_user_ids),
    )
