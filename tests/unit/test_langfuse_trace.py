from __future__ import annotations

import logging
import subprocess

from slack_cli_agent.observability import langfuse_trace
from slack_cli_agent.observability.langfuse_trace import LangfuseTraceReader

_GOOD_TOOL = "TOOL\t메인\tAgent\t8\t897\t183"


def _run_with(
    monkeypatch, stdout: str = "", stderr: str = "", returncode: int = 0,
    outputs: list[str] | None = None,
):
    calls: list[list[str]] = []

    def fake(args, **kwargs):
        calls.append(list(args))
        out = outputs[min(len(calls), len(outputs)) - 1] if outputs else stdout
        return subprocess.CompletedProcess(args, returncode, out, stderr)

    monkeypatch.setattr(subprocess, "run", fake)
    return calls


def test_stderr_credentials_are_masked_and_cut() -> None:
    text = "Auth failed password=hunter2 token: abc123 --secret s3cr3t " + "x" * 200
    out = langfuse_trace._safe_stderr(text)
    assert "hunter2" not in out and "abc123" not in out and "s3cr3t" not in out
    assert "password=***" in out
    assert len(out) <= 80


def test_stderr_drops_echoed_query() -> None:
    out = langfuse_trace._safe_stderr("Code: 47. Unknown column (in SELECT span_id FROM events_core)")
    assert "events_core" not in out


def test_nonzero_exit_logs_masked_stderr(monkeypatch, caplog) -> None:
    _run_with(monkeypatch, stderr="bad password=hunter2", returncode=1)
    with caplog.at_level(logging.WARNING):
        assert LangfuseTraceReader(enabled=True).read("sess1234", 0, 10) is None
    assert "hunter2" not in caplog.text


def test_timeout_log_has_type_not_argv(monkeypatch, caplog) -> None:
    def boom(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 1)

    monkeypatch.setattr(subprocess, "run", boom)
    with caplog.at_level(logging.WARNING):
        assert LangfuseTraceReader(enabled=True).read("sess1234", 0, 10) is None
    assert "TimeoutExpired" in caplog.text
    assert "SELECT" not in caplog.text and "--param" not in caplog.text


def test_nan_and_inf_rows_are_skipped_and_counted(monkeypatch, caplog) -> None:
    rows = "\n".join([
        "TOOL\t메인\tBad\t1\tnan\t1",
        "TOOL\t메인\tInf\t1\t1\tinf",
        "TOOL\t메인\tShort\t1",
        _GOOD_TOOL,
    ])
    _run_with(monkeypatch, stdout=rows)
    with caplog.at_level(logging.WARNING):
        trace = LangfuseTraceReader(enabled=True).read("sess", 0, 10)
    assert trace is not None
    assert [tool.name for tool in trace.tools] == ["Agent"]
    assert "3 개" in caplog.text


def test_server_limits_stay_below_client_timeout(monkeypatch) -> None:
    calls = _run_with(monkeypatch, stdout=_GOOD_TOOL)
    LangfuseTraceReader(enabled=True, timeout_sec=10.0).read("sess", 0, 10)
    words = calls[0]
    limit = next(w for w in words if w.startswith("--max_execution_time="))
    assert int(limit.split("=")[1]) < 10
    assert any(w.startswith("--max_memory_usage=") for w in words)


def test_trace_that_lands_after_first_read_is_found(monkeypatch) -> None:
    calls = _run_with(monkeypatch, outputs=["", "", _GOOD_TOOL])
    pauses: list[float] = []
    monkeypatch.setattr(langfuse_trace, "_pause", pauses.append)
    reader = LangfuseTraceReader(enabled=True, ingest_wait_sec=4.0)
    found = reader.lookup("sess", 0, 10)
    assert found.trace is not None
    assert len(calls) == 3
    assert pauses == [langfuse_trace.INGEST_POLL_SEC] * 2


def test_empty_result_gives_up_after_the_wait(monkeypatch) -> None:
    calls = _run_with(monkeypatch, outputs=[""])
    pauses: list[float] = []
    monkeypatch.setattr(langfuse_trace, "_pause", pauses.append)
    reader = LangfuseTraceReader(enabled=True, ingest_wait_sec=6.0)
    found = reader.lookup("sess", 0, 10)
    assert found.trace is None
    assert "기록이 없습니다" in found.unavailable
    assert len(calls) == 4
    assert sum(pauses) == 3 * langfuse_trace.INGEST_POLL_SEC


def test_failed_query_is_not_retried(monkeypatch) -> None:
    calls = _run_with(monkeypatch, stderr="boom", returncode=1)
    pauses: list[float] = []
    monkeypatch.setattr(langfuse_trace, "_pause", pauses.append)
    reader = LangfuseTraceReader(enabled=True, ingest_wait_sec=10.0)
    assert reader.lookup("sess", 0, 10).trace is None
    assert len(calls) == 1
    assert pauses == []


def test_settings_enable_the_ingest_wait() -> None:
    from slack_cli_agent.config.settings import RuntimeSettings

    reader = LangfuseTraceReader.from_settings(RuntimeSettings(langfuse_trace_enabled=True))
    assert reader._ingest_wait_sec == langfuse_trace.INGEST_WAIT_SEC
