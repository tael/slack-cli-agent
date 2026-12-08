from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from slack_cli_agent.engine.runner import EngineRunner
from slack_cli_agent.engine.stream import run_streaming


@pytest.fixture
def opened_stdin() -> Iterator[None]:
    r, w = os.pipe()
    saved = os.dup(0)
    os.dup2(r, 0)
    try:
        yield
    finally:
        os.dup2(saved, 0)
        for fd in (saved, r, w):
            os.close(fd)


@pytest.mark.usefixtures("opened_stdin")
def test_streaming_path_does_not_inherit_stdin(tmp_path) -> None:
    done = run_streaming(["cat"], str(tmp_path), 5, None, lambda _line: None)
    assert done.returncode == 0
    assert done.stdout == ""


@pytest.mark.usefixtures("opened_stdin")
def test_default_path_does_not_inherit_stdin(tmp_path) -> None:
    done = EngineRunner._default_runner(["cat"], str(tmp_path), 5)
    assert done.returncode == 0
    assert done.stdout == ""
