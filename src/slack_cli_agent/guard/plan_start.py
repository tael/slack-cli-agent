"""Old path of the prompt start hook, kept for turns whose settings were written before the move."""

from __future__ import annotations

import sys
from pathlib import Path

try:
    from slack_cli_agent.guard import prompt_start
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from slack_cli_agent.guard import prompt_start

if __name__ == "__main__":
    sys.exit(prompt_start.main(sys.argv))
