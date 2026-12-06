"""Per-bot extension points.

`BotPlugin` is the only way to keep org-specific features (internal
workflow-tool integration, an internal API helpdesk mode, a coach mode) out
of core code. Every hook defaults to an empty sequence, so a plugin only
overrides what it needs.
"""

from __future__ import annotations

from abc import ABC
from collections.abc import Sequence
from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from ..admin.command import AdminCommand
    from ..auth.policy import AccessExtension
    from ..engine.base import Engine
    from ..guard.base import OutputGuard
    from ..preflight.check import PreflightCheck
    from ..prompt.sections import PromptSection
    from .hooks import BackgroundJob, EventHandler


class BotPlugin(ABC):
    name: ClassVar[str]
    #: The loader constructs the plugin with the bot's Profile instead of no
    #: arguments.
    takes_profile: ClassVar[bool] = False

    def access_extensions(self) -> Sequence[AccessExtension]:
        return ()

    def admin_commands(self) -> Sequence[AdminCommand]:
        return ()

    def prompt_sections(self) -> Sequence[PromptSection]:
        return ()

    def output_guards(self) -> Sequence[OutputGuard]:
        return ()

    def preflight_checks(self) -> Sequence[PreflightCheck]:
        return ()

    def engines(self) -> Sequence[type[Engine]]:
        """Engine types this plugin adds. Kept as an extension point, like
        access policy and admin commands, rather than hardcoded — otherwise
        a caller couldn't plug in its own engine."""
        return ()

    def background_jobs(self) -> Sequence[BackgroundJob]:
        """Periodic jobs run in the worker or ingress process. One that
        calls the engine shares the max_concurrent cap with requests."""
        return ()

    def event_handlers(self) -> Sequence[EventHandler]:
        """Slack event hooks run on the ingress process after the core
        handlers, off the socket thread."""
        return ()
