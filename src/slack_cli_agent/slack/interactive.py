"""Builds the gateway's interactive handler from the secure_input and action_hooks settings."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ..config.profile import Profile
from ..config.settings import RuntimeSettings
from .action_hooks import ActionHooks, route
from .secure_input import SecureInput

Handler = Callable[[Mapping[str, Any]], dict[str, Any] | None]


def interactive_handler(
    client: Any,
    profile: Profile,
    settings: RuntimeSettings,
    *,
    on_saved: Callable[[dict[str, Any]], None],
    bot_user_id: Callable[[], str],
) -> Handler | None:
    """None when neither feature is on, so clicks keep being acked and dropped."""
    secure: Handler | None = None
    if settings.secure_input and profile.owner_user_id:
        secure = SecureInput(
            client,
            profile.owner_user_id,
            on_saved=on_saved,
            bot_user_id=bot_user_id, keychain_prefix=profile.name,
            reveal_state_path=profile.state_dir / "reveal_state.json",
        ).handle
    if settings.action_hooks:
        return route(ActionHooks(profile.state_dir / "actions"), secure)
    return secure
