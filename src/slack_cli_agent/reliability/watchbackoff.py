"""Spacing between engine checks of a watch whose outcome is still undecided."""

from __future__ import annotations

from ..config.settings import RuntimeSettings


def check_gap_sec(checks: int, settings: RuntimeSettings) -> float:
    """Minimum seconds since the last check before the next engine call.

    The first `watch_backoff_free_checks` checks keep the base gap, so a watch
    that settles quickly is noticed as fast as before. After that the gap
    doubles every `watch_backoff_block_checks` checks up to
    `watch_backoff_max_multiplier` times the base gap.
    """
    base = settings.watch_job_min_gap_sec
    over = checks - settings.watch_backoff_free_checks
    if over < 0:
        return base
    block = max(1, settings.watch_backoff_block_checks)
    multiplier = min(settings.watch_backoff_max_multiplier, 2.0 ** (over // block + 1))
    return base * max(1.0, multiplier)
