"""Autouse boot fixture for test_cli.py, kept here to hold that module under its length baseline."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def no_git_probe_at_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    """The boot record's git HEAD probe spawns git subprocesses; no test here reads it."""
    monkeypatch.setattr("slack_cli_agent.cli._installed_head", lambda: ("", False))
