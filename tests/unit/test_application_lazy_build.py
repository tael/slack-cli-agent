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
from slack_cli_agent.core.wiring import review as review_wiring
from slack_cli_agent.core.wiring import watch as watch_wiring

THREADS = 8


def _slow_counting(original: type, built: list[Any]) -> type:
    class Slow(original):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            built.append(self)
            time.sleep(0.05)
            super().__init__(*args, **kwargs)

    return Slow


def _call_together(call: Any) -> list[Any]:
    barrier = threading.Barrier(THREADS)
    results: list[Any] = [None] * THREADS
    errors: list[BaseException] = []

    def run(index: int) -> None:
        try:
            barrier.wait()
            results[index] = call()
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    return results


@pytest.fixture
def app(tmp_path: Path) -> Application:
    return Application(write_profile(tmp_path), FakeSlackClient())


@pytest.mark.parametrize(
    ("getter", "module", "class_name"),
    [
        ("queue", application_module, "SqliteJobQueue"),
        ("audit", application_module, "AuditLog"),
        ("publisher", application_module, "MessagePublisher"),
        ("watch_jobs", watch_wiring, "WatchJobQueue"),
        ("admin_claims", application_module, "AdminClaims"),
        ("connection_epochs", application_module, "SqliteConnectionEpochs"),
        ("review_ledger", review_wiring, "ReviewLedger"),
        ("attachments", application_module, "AttachmentStore"),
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
        application_module, "DirectInvoker", _slow_counting(application_module.DirectInvoker, built),
    )
    results = _call_together(lambda: (app.engine, app.engine_invoker))
    assert len(built) == 1
    assert all(result[0] is results[0][0] and result[1] is results[0][1] for result in results)


def test_pipeline_is_assembled_only_once(app: Application, monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[Any] = []
    monkeypatch.setattr(
        application_module, "RequestPipeline", _slow_counting(application_module.RequestPipeline, built),
    )
    results = _call_together(app.pipeline)
    assert len(built) == 1
    assert all(result is results[0] for result in results)
