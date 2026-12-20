"""Lifecycle metadata for every PreToolUse guard, and the rule that judges it.

One row per guard in ``pretool.dispatch.ORDER``. The table only records the
state and the criteria; it does not change how a guard runs. ``evaluate`` is
a pure function that turns observed stats into a recommended state.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

State = Literal["shadow", "deny", "retired"]
Category = Literal["efficiency", "safety", "policy", "context"]

PROMOTE_AFTER_DAYS = 3
DEMOTE_PRECISION_BELOW = 0.2
RETIRE_AFTER_IDLE_DAYS = 60

_SINCE = date(2026, 12, 20)  # date the table was first written


@dataclass(frozen=True)
class GuardLifecycle:
    name: str
    state: State
    category: Category
    since: date
    # None means the rule does not apply to this guard.
    promote_after_days: int | None = None
    demote_precision_below: float | None = None
    retire_after_idle_days: int | None = None
    note: str = ""


@dataclass(frozen=True)
class GuardStats:
    state: State
    days_in_state: int
    # Share of hits that were true positives; None when there is no verdict yet.
    precision: float | None = None
    # Days since the guard last denied; None when it never denied.
    days_since_last_deny: int | None = None
    # How long the guard has existed, for the never-denied case.
    days_since_since: int = 0


def _efficiency(name: str, note: str = "") -> GuardLifecycle:
    return GuardLifecycle(
        name,
        "deny",
        "efficiency",
        _SINCE,
        promote_after_days=PROMOTE_AFTER_DAYS,
        demote_precision_below=DEMOTE_PRECISION_BELOW,
        retire_after_idle_days=RETIRE_AFTER_IDLE_DAYS,
        note=note,
    )


def _fixed(name: str, category: Category, note: str = "") -> GuardLifecycle:
    # Safety and policy guards are never auto-demoted or retired.
    return GuardLifecycle(name, "deny", category, _SINCE, note=note)


LIFECYCLE: tuple[GuardLifecycle, ...] = (
    GuardLifecycle(
        "lite_counter",
        "shadow",
        "context",
        _SINCE,
        note="counts calls and promotes the lite plan; never denies",
    ),
    _fixed("main_direct_guard", "policy", "delegating turn: main calls only workers"),
    _efficiency("turn_budget"),
    _efficiency("agent_cap", "inert until a plan carries a change field"),
    _fixed("restart_guard", "safety", "self-restart from inside a turn deadlocks"),
    _fixed("profile_edit_guard", "safety"),
    _fixed("payment_secret_guard", "safety"),
    _fixed("credential_read_guard", "safety"),
    _fixed("install_guard", "policy"),
    _efficiency("scan_guard"),
    _efficiency("sleep_poll_guard"),
    _efficiency("wide_grep_guard"),
    _fixed("wrapper_bypass_guard", "policy"),
    _fixed("commit_bypass_guard", "safety"),
    _efficiency("serial_read_guard"),
    _efficiency("plan_scope_guard", "denies the first worker call of a single-change turn"),
    _fixed("plan_agent_gate", "policy"),
    _fixed("plan_gate", "context", "injects the plan once and never denies"),
    _efficiency("delegation_guard"),
    _efficiency("brief_guard", "denies a probe, analyst or lookup brief without a file target or stop condition once"),
    _fixed("plan_steps", "policy"),
    _efficiency("repeat_guard"),
    _fixed("browser_route_guard", "policy"),
    _efficiency("vendor_path_guard"),
    _efficiency("fetch_blocked_domain_guard"),
    _efficiency("fetch_repeat_guard"),
)

BY_NAME: dict[str, GuardLifecycle] = {row.name: row for row in LIFECYCLE}


def evaluate(meta: GuardLifecycle, stats: GuardStats) -> State:
    """The state the criteria recommend for a guard, given its stats."""
    if stats.state == "retired":
        return "retired"
    low = (
        meta.demote_precision_below is not None
        and stats.precision is not None
        and stats.precision < meta.demote_precision_below
    )
    if stats.state == "deny":
        if low:
            return "shadow"
        if meta.retire_after_idle_days is not None:
            idle = stats.days_since_last_deny
            if idle is None:
                idle = stats.days_since_since
            if idle >= meta.retire_after_idle_days:
                return "retired"
        return "deny"
    if low:
        return "shadow"
    if meta.promote_after_days is not None and stats.days_in_state >= meta.promote_after_days:
        return "deny"
    return "shadow"
