"""Value types of the issue manager: the deferral signal, its configuration, the replaceable ports and a run's end."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import outside_text
from owner_report import Gh


class Deferred(Exception):
    """A round that ends without counting against the issue: retry after `until`, else back off."""

    def __init__(self, reason: str, until: float | None = None) -> None:
        super().__init__(reason)
        self.until = until


@dataclass(frozen=True)
class Config:
    alias: str
    checkout: Path
    state_dir: Path
    claude: str
    env: Mapping[str, str]
    # Issues run side by side.
    runs: int = 1

    @property
    def sid(self) -> str:
        return f"im-{self.alias}"


@dataclass(frozen=True)
class Ports:
    """Everything outside the process that tests replace."""

    gh: Gh
    clock: Callable[[], float]
    time: Callable[[], float]
    sleep: Callable[[float], None]
    wait: Callable[[subprocess.Popen[bytes], float], None]
    head: Callable[[], str]
    contains: Callable[[str, str], bool]
    workspace: Callable[[int, str], Path]
    jitter: Callable[[float], float]
    triage: Callable[[outside_text.Ask, Callable[[], bool]], set[int]]
    sweep: Callable[[set[int]], object] = lambda _open: None
    free_bytes: Callable[[], int] = lambda: sys.maxsize
    ensure_hooks: Callable[[], object] = lambda: None
    available_memory: Callable[[], int | None] = lambda: None


@dataclass(frozen=True)
class Unit:
    """One claimed issue about to be run, with what belongs to that run alone."""

    issue: dict[str, Any]
    # Why the issue was taken on as a stall; empty for any other run.
    stall: str = ""

    @property
    def number(self) -> int:
        return int(self.issue["number"])


@dataclass(frozen=True)
class Run:
    """How one claude run ended: exited, stopped, timeout, lost, renew_dead or lingering."""

    end: str
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
