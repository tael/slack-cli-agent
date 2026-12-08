"""UsageCheck tests.

The operator's script does the judging and notifying; the bot only runs it
periodically and records the result.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from slack_cli_agent.core.usage_check import CommandResult, UsageCheck


def _success(output: str = "잔여 62%") -> CommandResult:
    return CommandResult(returncode=0, stdout=output, stderr="")


def test_without_a_command_it_does_not_execute() -> None:
    gets_invoked: list[Sequence[str]] = []

    def run(command: Sequence[str], timeout_sec: float) -> CommandResult:
        gets_invoked.append(command)
        return _success()

    check = UsageCheck(command=(), run=run)

    assert check.check_once() is False
    assert gets_invoked == []


def test_the_command_is_called_with_the_configured_timeout() -> None:
    record: list[tuple[Sequence[str], float]] = []

    def run(command: Sequence[str], timeout_sec: float) -> CommandResult:
        record.append((command, timeout_sec))
        return _success()

    check = UsageCheck(command=("usage.py", "--check"), run=run, timeout_sec=30.0)

    assert check.check_once() is True
    assert record == [(("usage.py", "--check"), 30.0)]


def test_success_records_stdout(caplog) -> None:  # type: ignore[no-untyped-def]
    check = UsageCheck(command=("usage.py",), run=lambda cmd, timeout: _success("잔여 62%"))

    with caplog.at_level(logging.INFO):
        check.check_once()

    assert "잔여 62%" in caplog.text


def test_a_nonzero_exit_code_is_left_as_a_warning(caplog) -> None:  # type: ignore[no-untyped-def]
    failure = CommandResult(returncode=2, stdout="", stderr="한도 파일 없음")
    check = UsageCheck(command=("usage.py",), run=lambda cmd, timeout: failure)

    with caplog.at_level(logging.INFO):
        assert check.check_once() is True

    assert "한도 파일 없음" in caplog.text
    assert any(record.levelno == logging.WARNING for record in caplog.records)


def test_execution_raising_exception_does_not_break_cycle(caplog) -> None:  # type: ignore[no-untyped-def]
    def raises(command: Sequence[str], timeout_sec: float) -> CommandResult:
        raise OSError("실행 파일 없음")

    check = UsageCheck(command=("usage.py",), run=raises)

    with caplog.at_level(logging.INFO):
        assert check.check_once() is True

    assert "실행 파일 없음" in caplog.text


def test_long_output_is_truncated_when_recorded(caplog) -> None:  # type: ignore[no-untyped-def]
    check = UsageCheck(command=("usage.py",), run=lambda cmd, timeout: _success("가" * 500))

    with caplog.at_level(logging.INFO):
        check.check_once()

    assert "가" * 201 not in caplog.text
