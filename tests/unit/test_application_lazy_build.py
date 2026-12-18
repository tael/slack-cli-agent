"""Concurrent first calls to an Application getter build one shared instance."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest
from test_application import FakeSlackClient, write_profile

from slack_cli_agent.core import application as application_module
from slack_cli_agent.core.application import Application
from slack_cli_agent.core.pipeline import RequestPipeline
from slack_cli_agent.core.wiring import engine_policy as engine_policy_wiring
from slack_cli_agent.core.wiring import health as health_wiring
from slack_cli_agent.core.wiring import pipeline as pipeline_wiring
from slack_cli_agent.core.wiring import review as review_wiring
from slack_cli_agent.core.wiring import slack_ports as slack_ports_wiring
from slack_cli_agent.core.wiring import watch as watch_wiring
from slack_cli_agent.engine.invokers import DirectInvoker

THREADS = 8
BARRIER_TIMEOUT_SEC = 10.0
JOIN_TIMEOUT_SEC = 20.0


def _slow_counting(original: type, built: list[Any]) -> type:
    class Slow(original):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            built.append(self)
            time.sleep(0.05)
            super().__init__(*args, **kwargs)

    return Slow


def _call_together(call: Any, *, barrier_timeout: float = BARRIER_TIMEOUT_SEC) -> list[Any]:
    barrier = threading.Barrier(THREADS, timeout=barrier_timeout)
    results: list[Any] = [None] * THREADS
    errors: list[BaseException] = []

    def run(index: int) -> None:
        try:
            barrier.wait()
            results[index] = call()
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(JOIN_TIMEOUT_SEC)
    stuck = [thread for thread in threads if thread.is_alive()]
    assert not stuck, f"스레드 {len(stuck)}개가 {JOIN_TIMEOUT_SEC}초 안에 끝나지 않았다"
    assert not errors, errors
    return results


@pytest.fixture
def app(tmp_path: Path) -> Application:
    return Application(write_profile(tmp_path), FakeSlackClient())


@pytest.mark.parametrize(
    ("getter", "module", "class_name"),
    [
        ("queue", slack_ports_wiring, "SqliteJobQueue"),
        ("audit", slack_ports_wiring, "AuditLog"),
        ("publisher", slack_ports_wiring, "MessagePublisher"),
        ("watch_jobs", watch_wiring, "WatchJobQueue"),
        ("admin_claims", application_module, "AdminClaims"),
        ("connection_epochs", health_wiring, "SqliteConnectionEpochs"),
        ("review_ledger", review_wiring, "ReviewLedger"),
        ("attachments", health_wiring, "AttachmentStore"),
    ],
)
def test_concurrent_first_calls_create_only_one(
    app: Application, monkeypatch: pytest.MonkeyPatch, getter: str, module: Any, class_name: str,
) -> None:
    built: list[Any] = []
    monkeypatch.setattr(module, class_name, _slow_counting(getattr(module, class_name), built))
    results = _call_together(getattr(app, getter))
    assert len(built) == 1
    assert all(result is results[0] for result in results)


def test_engine_and_caller_are_made_as_a_pair(app: Application, monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[Any] = []
    monkeypatch.setattr(
        engine_policy_wiring, "DirectInvoker", _slow_counting(DirectInvoker, built),
    )
    results = _call_together(lambda: (app.engine, app.engine_invoker))
    assert len(built) == 1
    assert all(result[0] is results[0][0] and result[1] is results[0][1] for result in results)


def test_pipeline_is_assembled_only_once(app: Application, monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[Any] = []
    monkeypatch.setattr(
        pipeline_wiring, "RequestPipeline", _slow_counting(RequestPipeline, built),
    )
    results = _call_together(app.pipeline)
    assert len(built) == 1
    assert all(result is results[0] for result in results)


class _FirstThreadDiesBeforeTarget(threading.Thread):
    started_count = 0

    def run(self) -> None:
        type(self).started_count += 1
        if type(self).started_count == 1:
            raise RuntimeError("thread died before reaching the barrier")
        super().run()


def test_a_thread_that_dies_before_the_barrier_fails_fast_instead_of_hanging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_FirstThreadDiesBeforeTarget, "started_count", 0)
    monkeypatch.setattr(threading, "Thread", _FirstThreadDiesBeforeTarget)
    monkeypatch.setattr(threading, "excepthook", lambda args: None)
    started = time.monotonic()
    with pytest.raises(AssertionError):
        _call_together(lambda: None, barrier_timeout=0.5)
    assert time.monotonic() - started < 10.0
