"""Assembly of the engine, its invoker and the access and tool policies."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from ...auth.delegation import DelegationLedger
from ...auth.execution_policy import ExecutionPolicy
from ...auth.policy import AccessPolicy
from ...auth.tools import ALWAYS_SKILLS, ToolPolicy
from ...config.operator_mcp import owner_mcp_tool_patterns
from ...engine.base import Engine
from ...engine.claude_accounts import rotating_runner
from ...engine.runner import (
    DirectInvoker,
    EngineInvoker,
    EngineRunner,
    FallbackEngine,
    FallbackInvoker,
)
from ...engine.switcher import EngineSwitcher

if TYPE_CHECKING:
    from ..application import Application

log = logging.getLogger("slack_cli_agent.core.application")


class EnginePolicyWiring:
    def __init__(self, app: Application) -> None:
        self._app = app

    def engine(self) -> Engine:
        """Wraps the primary engine in a FallbackEngine when a fallback is configured.

        The invoker is built in the same step, so the two always pair up."""
        app = self._app
        return app._once("_engine", self._build)

    def _build(self) -> Engine:
        app = self._app
        primary = app._registry.create(app._profile.primary_engine.type, app._profile, app._settings)
        fallback_spec = app._profile.fallback_engine
        runner = self.runner()
        notify = app._notify_owner if app._profile.owner_user_id else None
        if fallback_spec is None:
            app._invoker = DirectInvoker(runner, primary, notify=notify)
            return primary
        secondary = app._registry.create(fallback_spec.type, app._profile, app._settings)
        fallback = FallbackEngine(
            primary,
            secondary,
            EngineSwitcher(app._profile.paths.engine_state),
            rotating_runner(runner, primary, app._profile),
            # With no owner configured only the notice is skipped; the switch still happens.
            notify=notify,
        )
        # Passing the runner directly would bypass this class's fallback-switch logic.
        app._invoker = FallbackInvoker(fallback)
        return fallback

    def invoker(self) -> EngineInvoker:
        """One step of engine execution; callers don't need to know whether a fallback is active."""
        app = self._app
        if app._invoker is None:
            # building the engine builds its invoker
            _ = self.engine()
        assert app._invoker is not None
        return app._invoker

    def runner(self) -> EngineRunner:
        """No policy is pinned here: the runner asks each Engine for its own, so a
        fallback turn runs under the secondary's home rather than the primary's.
        """
        app = self._app
        return EngineRunner(app._settings, audit=app.audit(), manifest_dir=app._profile.state_dir / "system-prompts")

    def execution_policy(self) -> ExecutionPolicy:
        """One answer to 'what must the engine guarantee' for every caller
        that builds an EngineRequest outside the pipeline."""
        app = self._app

        def build() -> ExecutionPolicy:
            return ExecutionPolicy()

        return app._once("_execution_policy", build)

    def access_policy(self) -> AccessPolicy:
        app = self._app

        def build() -> AccessPolicy:
            extensions = [e for p in app._plugins for e in p.access_extensions()]
            ledger_path = app._profile.delegation_ledger
            delegation = (
                DelegationLedger(
                    ledger_path,
                    self_user_id=lambda: app.identity.user_id,
                    own_name=app._profile.name,
                    delegator=app._profile.delegation_by,
                    reply_origin=(app._profile.delegation_record if app._profile.delegation_reply_only else None),
                )
                if ledger_path is not None
                else None
            )
            return AccessPolicy(
                app._profile,
                app._channels,
                extensions,
                delegation=delegation,
            )

        return app._once("_access_policy", build)

    def readable_dirs(self) -> tuple[Path, ...]:
        """Directories every engine call may read. One place so the watch
        check and the normal path cannot drift apart.

        attach_dir is deliberately not here: it holds every conversation's
        saved files under one root, so listing it would let one request's
        engine browse every other conversation's attachments. The pipeline
        adds only the specific subdirectory a request's own files live in."""
        app = self._app
        return (
            app._profile.paths.persona,
            app._profile.paths.prompts,
            app._profile.paths.watch_out,
            *app._profile.extra_readable_dirs,
        )

    def tool_policy(self) -> ToolPolicy:
        app = self._app

        def build() -> ToolPolicy:
            extensions = [e for p in app._plugins for e in p.access_extensions()]
            return ToolPolicy(
                app._settings.base_tools,
                app._settings.owner_tools + owner_mcp_tool_patterns(app._profile.mcp_servers),
                extensions,
                channel_tools=app.access_policy.channel_tools_for,
                always_skills=app._settings.always_skills or ALWAYS_SKILLS,
                operator_level=app.access_policy.operator_level,
                operator_tools=app._settings.operator_tools,
                readonly_tools=app._settings.readonly_tools,
            )

        return app._once("_tool_policy", build)
