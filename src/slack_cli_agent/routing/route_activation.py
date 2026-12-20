"""Turns a rule-router decision into a branch onto an existing pipeline path.

The router (workflow_router.route) only names a workflow. This module maps the
workflows that have a matching existing path to that path and builds the env the
path reads, so no new execution path exists:

- LITE: the planner's lite verdict runs for the turn (guard/lite, its open switch for the turn).
  Its own promotion rules (tool count, elapsed time, repository write) hand the
  turn back to the normal branch path when the guess was wrong.
- LITE_CHANGE: the single config-file change path (guard/lite_change), owner tiers only.

A workflow branches only when the profile lists it in `route_active` (empty keeps
every workflow record-only), the router matched a rule, and the request is not
longer than the workflow's cap. Everything else, and any unknown name, stays on
the default path.

A 1:1 DM has no workflow of its own: the owner DM already runs the interactive
path by channel type (auth/policy is_owner_dm_turn), so the router has nothing to add.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from slack_cli_agent.guard.lite import LITE_OPEN_ENV, SHADOW_MIN_N, SHADOW_THRESHOLD
from slack_cli_agent.routing.workflow_router import BOT_MAINTENANCE, FOLLOWUP, WEB_LOOKUP

LITE = "lite"
LITE_CHANGE = "lite_change"

#: Workflow -> the existing pipeline path it branches onto.
ROUTE_PATHS: Mapping[str, str] = {WEB_LOOKUP: LITE, FOLLOWUP: LITE, BOT_MAINTENANCE: LITE_CHANGE}

#: Longest request (characters) a workflow branches on. A long message that only
#: mentions a keyword in passing (a report quoting a price) is not a lookup.
ROUTE_MAX_CHARS: Mapping[str, int] = {WEB_LOOKUP: 120, BOT_MAINTENANCE: 120}

#: A workflow is worth listing in `route_active` when, over audited turns, at least
#: this share made at most guard/lite.SHADOW_MATCH_TOOLS tool calls, from at least
#: this many turns. Same bar as the lite gate.
ACTIVATION_THRESHOLD = SHADOW_THRESHOLD
ACTIVATION_MIN_TURNS = SHADOW_MIN_N


@dataclass(frozen=True)
class RouteActivation:
    """The workflows allowed to branch, and the env of the single-change path."""

    workflows: frozenset[str] = frozenset()
    change_env: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_names(cls, names: Collection[str], change_env: Mapping[str, str] | None = None) -> RouteActivation:
        return cls(frozenset(n for n in names if n in ROUTE_PATHS), dict(change_env or {}))

    def path_for(self, fields: Mapping[str, Any], text: str) -> str:
        """The existing path this request branches onto, or "" for the default path."""
        workflow = fields.get("route_workflow_id")
        if workflow not in self.workflows or not fields.get("route_matched"):
            return ""
        limit = ROUTE_MAX_CHARS.get(str(workflow))
        if limit is not None and len(text.strip()) > limit:
            return ""
        return ROUTE_PATHS[str(workflow)]

    def env(self, fields: Mapping[str, Any], text: str, *, owner: bool) -> dict[str, str]:
        """Env the branch adds to the turn; {} keeps the default path."""
        path = self.path_for(fields, text)
        if path == LITE:
            return {LITE_OPEN_ENV: "1"}
        if path == LITE_CHANGE and owner:
            return dict(self.change_env)
        return {}
