"""Fails when a guard module is missing from the fire-tally map (see guard_fire_tally.py)."""

from __future__ import annotations

import sys

from guard_fire_tally import main

if __name__ == "__main__":
    sys.exit(main(["--check-map"]))
