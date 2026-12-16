"""Worker shutdown ends the interactive claude groups that are still running."""

from __future__ import annotations

import pytest
from test_worker import make_worker


def test_worker_shutdown_terminates_live_interactive_children(
    database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    monkeypatch.setattr("slack_cli_agent.core.worker.terminate_live_interactive", lambda: calls.append(1))
    make_worker(database=database)[0].shutdown()
    assert calls == [1]
