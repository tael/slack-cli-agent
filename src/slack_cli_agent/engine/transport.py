"""Optional execution transport an engine may supply instead of the default subprocess call."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Protocol


class CompletedLike(Protocol):
    """What EngineRunner reads from a finished call; subprocess.CompletedProcess satisfies it."""

    stdout: str
    stderr: str
    returncode: int


class Transport(Protocol):
    """Same call shape as EngineRunner's default subprocess runner.

    Raises subprocess.TimeoutExpired at the deadline, as that runner does.
    """

    def run(
        self, cmd: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None,
        on_stdout_line: Callable[[str], None] | None = None,
    ) -> CompletedLike: ...
