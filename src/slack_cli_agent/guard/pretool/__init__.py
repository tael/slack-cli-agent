"""PreToolUse guards, wired into the engine as built-in defaults.

engine/claude.py invokes each module as ``<sys.executable> <module>.HOOK_SCRIPT``
through claude's ``--settings`` PreToolUse hooks. turn_budget, restart_guard,
install_guard, scan_guard, sleep_poll_guard and wrapper_bypass_guard run for
the ``Bash`` matcher, in that order; serial_read_guard, plan_gate,
delegation_guard, repeat_guard, browser_route_guard and vendor_path_guard run
for every tool. plan_gate only acts on a turn whose engine env carries
PLAN_GATE, and delegation_guard only on a delegating turn with a plan.

The deny reply, shell splitting and transcript reading come from
guard/hookkit, which every script imports from the installed package, or
from the src root next to it when run from a checkout.
"""
