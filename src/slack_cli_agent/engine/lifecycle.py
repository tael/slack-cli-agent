"""Process-lifetime state the engine layer keeps between requests.

Only the settings ledger lives here today. It records what the settings
files held when this process first read them, so a file removed or emptied
afterwards stops the turn instead of running it without a deny list.

The baseline must span the whole boot, so nothing on the production path may
reset it. The only caller is test isolation: one interpreter runs many tests,
which would otherwise judge one test's files against an earlier test's
readings.
"""

from __future__ import annotations

from .claude_settings import reset_settings_ledger


def reset_engine_state() -> None:
    """Drop what the engine layer remembers from an earlier bot run."""
    reset_settings_ledger()
