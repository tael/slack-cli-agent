"""Environment of an interactive claude turn."""

from __future__ import annotations

from collections.abc import Mapping

TEAMS_FLAG = "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"
INTERACTIVE_TERM = "xterm-256color"


def interactive_env(env: Mapping[str, str]) -> dict[str, str]:
    """Copy of env for a pty run.

    CI is dropped because CI=1 disables agent teams (measured). Background
    task switches such as CLAUDE_CODE_DISABLE_BACKGROUND_TASKS stay as they are.
    """
    result = dict(env)
    result.pop("CI", None)
    result[TEAMS_FLAG] = "1"
    result["TERM"] = INTERACTIVE_TERM
    return result
