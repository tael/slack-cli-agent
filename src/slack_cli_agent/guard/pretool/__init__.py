"""PreToolUse guards, wired into the engine as built-in defaults.

engine/claude.py registers one hook, ``<sys.executable> dispatch.HOOK_SCRIPT``,
through claude's ``--settings``. The dispatcher runs every guard in-process
in dispatch.ORDER: turn_budget, restart_guard, install_guard, scan_guard,
sleep_poll_guard, long_run_guard, wide_grep_guard and wrapper_bypass_guard for Bash calls only, then
credential_read_guard, grep_syntax_guard, serial_read_guard, the plan_steps gate,
repeat_guard, browser_route_guard, vendor_path_guard for every tool, glob_nomatch_guard (Bash
only), fetch_blocked_domain_guard and fetch_repeat_guard for every tool.

Each guard exposes ``check(call)`` and still runs alone through its own
HOOK_SCRIPT. The runner, reply and log, shell splitting and transcript
reading come from guard/hookkit, which every script imports from the
installed package, or from the src root next to it when run from a checkout.
"""
