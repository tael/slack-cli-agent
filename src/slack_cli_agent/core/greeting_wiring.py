"""Assembly of the greeting and chat calls from the profile's persona, account and engine."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .chat_call import CHAT
from .errors import ConfigError
from .fast_ack_wiring import fast_ack_environment
from .greeting import GREETING, CallProfile, GreetingCall

if TYPE_CHECKING:
    from .application import Application


def greeting_call_for(app: Application) -> GreetingCall | None:
    """None when settings.greeting_fast_path is off."""
    return _call(app, GREETING, "greeting") if app.settings.greeting_fast_path else None


def chat_call_for(app: Application) -> GreetingCall | None:
    """None when settings.chat_fast_path is off."""
    return _call(app, CHAT, "chat") if app.settings.chat_fast_path else None


def _call(app: Application, profile: CallProfile, name: str) -> GreetingCall:

    def binary() -> Path | None:
        try:
            return getattr(getattr(app.engine, "spec", None), "binary", None)
        except ConfigError:
            return None

    paths = app.profile.paths
    return GreetingCall(
        persona=paths.persona / "PERSONA.md", workdir=paths.tmp / name,
        environment=lambda: fast_ack_environment(app), serving=lambda: app.engine.serving_name(), binary=binary,
        prewarm=bool(app.profile.owner_user_ids), profile=profile,
    )
