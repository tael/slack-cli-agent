from __future__ import annotations

import logging
import threading

import pytest

from slack_cli_agent.core.spawn import InlineTaskSpawner, ThreadTaskSpawner


def test_inline_runs_in_place() -> None:
    done: list[str] = []
    InlineTaskSpawner().spawn("점검", lambda: done.append("했다"))
    assert done == ["했다"]


def test_inline_records_the_exception_and_does_not_pass_it_to_the_caller(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If the exception propagates, the Slack event handler stops receiving later events."""
    def boom() -> None:
        raise RuntimeError("터졌다")

    with caplog.at_level(logging.ERROR):
        InlineTaskSpawner().spawn("점검", boom)

    assert "터졌다" in caplog.text


def test_thread_does_not_block_the_caller() -> None:
    released = threading.Event()
    finished = threading.Event()

    def work() -> None:
        released.wait(5)
        finished.set()

    ThreadTaskSpawner().spawn("점검", work)
    assert not finished.is_set()
    released.set()
    assert finished.wait(5)


def test_records_an_exception_raised_inside_the_thread(caplog: pytest.LogCaptureFixture) -> None:
    done = threading.Event()

    def boom() -> None:
        try:
            raise RuntimeError("터졌다")
        finally:
            done.set()

    with caplog.at_level(logging.ERROR):
        ThreadTaskSpawner().spawn("점검", boom)
        assert done.wait(5)
        for thread in threading.enumerate():
            if thread.name == "점검":
                thread.join(5)

    assert "터졌다" in caplog.text
