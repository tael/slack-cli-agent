"""PostToolUse hooks, wired into the engine as built-in defaults.

Same shape as guard/pretool/: engine/claude.py invokes each module as
``<sys.executable> <module>.HOOK_SCRIPT`` through claude's ``--settings``.
These never block a tool call; they only add context after one ran.
"""
