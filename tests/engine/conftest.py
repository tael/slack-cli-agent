"""Keeps tests/engine runnable in CI: no engine CLI, no login, no billing."""

from __future__ import annotations

import pytest

from slack_cli_agent.engine import runner as runner_module


@pytest.fixture(autouse=True)
def _no_engine_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(cmd, *args, **kwargs):
        raise AssertionError(f"tests/engine 은 실제 엔진 CLI 를 부르지 않는다 : {cmd[:1]}")

    monkeypatch.setattr(runner_module, "run_streaming", refuse)
