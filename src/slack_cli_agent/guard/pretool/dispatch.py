"""PreToolUse dispatcher: every engine-default guard in one hook process.

engine/claude.py registers this script once under matcher ``*``. It reads the
hook payload once and runs the guards in ORDER in-process: the Bash guards
only for Bash calls, then the all-tools guards. The first deny wins and later
guards do not run. hookkit.run_guards holds the rules for context, rewrites
and a guard that raises.

Each guard module still runs alone as ``<python> <module>.py`` with the same
reply and log shape.

Never fails the tool call -- every path ends in exit 0.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import hookkit
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from slack_cli_agent.guard import hookkit

HOOK_SCRIPT = Path(__file__).resolve()

_PRETOOL = "slack_cli_agent.guard.pretool."

#: (guard name, module, Bash only), in the order the guards run. Cheap
#: in-memory checks come first; main_direct_guard, turn_budget and
#: restart_guard deny before any guard touches the disk.
ORDER: tuple[tuple[str, str, bool], ...] = (
    # Counts and promotes a lite turn; never denies, and must run before main_direct_guard reads the plan.
    ("lite_counter", _PRETOOL + "lite_counter", False),
    # Next, so a main call gets one reason whichever guard would also deny it.
    ("main_direct_guard", _PRETOOL + "main_direct_guard", False),
    # Not Bash only: it also holds an Agent call back when the turn is nearly out of time.
    ("turn_budget", _PRETOOL + "turn_budget", False),
    ("agent_cap", _PRETOOL + "agent_cap", False),
    ("restart_guard", _PRETOOL + "restart_guard", True),
    # Not Bash only: a script that runs the profile command can be written with Write.
    ("profile_edit_guard", _PRETOOL + "profile_edit_guard", False),
    # Not Bash only: Write and Edit can reach the owner's payment files too.
    ("payment_secret_guard", _PRETOOL + "payment_secret_guard", False),
    # Not Bash only: Read and Grep can open the bot credential files too.
    ("credential_read_guard", _PRETOOL + "credential_read_guard", False),
    ("install_guard", _PRETOOL + "install_guard", True),
    ("scan_guard", _PRETOOL + "scan_guard", True),
    ("sleep_poll_guard", _PRETOOL + "sleep_poll_guard", True),
    ("wide_grep_guard", _PRETOOL + "wide_grep_guard", True),
    ("wrapper_bypass_guard", _PRETOOL + "wrapper_bypass_guard", True),
    # Rewrite only: the prefix never denies, so it sits after every Bash guard that judges the input as written.
    ("glob_nomatch_guard", _PRETOOL + "glob_nomatch_guard", True),
    # Grep only in effect: a pattern or glob ripgrep cannot compile is rewritten or denied before the search.
    ("grep_syntax_guard", _PRETOOL + "grep_syntax_guard", False),
    # Not Bash only: the apply-request marker can be written with Write too.
    ("commit_bypass_guard", _PRETOOL + "commit_bypass_guard", False),
    ("serial_read_guard", _PRETOOL + "serial_read_guard", False),
    # Before the plan guards, so a vault call without a save request gets this reason first.
    ("vault_write_guard", _PRETOOL + "vault_write_guard", False),
    # Before plan_agent_gate: a worker call on a single-change turn is turned back once.
    ("plan_scope_guard", _PRETOOL + "plan_scope_guard", False),
    ("plan_agent_gate", _PRETOOL + "plan_agent_gate", False),
    ("plan_gate", _PRETOOL + "plan_gate", False),
    ("delegation_guard", _PRETOOL + "delegation_guard", False),
    ("agent_schema_guard", _PRETOOL + "agent_schema_guard", False),
    # After plan delivery, so the plan reaches the main before a thin brief is turned back.
    ("brief_guard", _PRETOOL + "brief_guard", False),
    ("plan_steps", "slack_cli_agent.guard.plan_steps", False),
    ("repeat_guard", _PRETOOL + "repeat_guard", False),
    ("browser_route_guard", _PRETOOL + "browser_route_guard", False),
    ("vendor_path_guard", _PRETOOL + "vendor_path_guard", False),
    ("fetch_blocked_domain_guard", _PRETOOL + "fetch_blocked_domain_guard", False),
    ("fetch_repeat_guard", _PRETOOL + "fetch_repeat_guard", False),
    # Reads the worker's own transcript, so it runs last. A read-only worker past its wait cap is told to return.
    ("worker_wait_cap", _PRETOOL + "worker_wait_cap", False),
)


def _lazy(module: str) -> hookkit.Check:
    """The module's check, imported on first use so a guard that fails to
    import is skipped like one that raises, not the whole hook."""

    def check(call: hookkit.Call) -> hookkit.GuardResult | None:
        result: hookkit.GuardResult | None = importlib.import_module(module).check(call)
        return result

    return check


def guards() -> list[hookkit.Guard]:
    return [hookkit.Guard(name, _lazy(module), bash_only) for name, module, bash_only in ORDER]


def main(argv: list[str]) -> int:
    return hookkit.serve(guards())


if __name__ == "__main__":
    sys.exit(main(sys.argv))
