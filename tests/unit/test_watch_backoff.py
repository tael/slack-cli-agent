"""Spacing of undecided watch checks and the model they run on."""

from __future__ import annotations

from typing import Any

import pytest
from test_application import FakeSlackClient, _prompt_assembly_stub, write_profile
from test_watchrunner import checker, clocked_queue, config, response

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.application import Application
from slack_cli_agent.engine.runner import EngineRunner
from slack_cli_agent.guard.watch import WATCH_STILL_TAG
from slack_cli_agent.reliability.watchbackoff import check_gap_sec
from slack_cli_agent.reliability.watchjobs import WatchJob
from slack_cli_agent.reliability.watchresult import WatchOutcome
from slack_cli_agent.storage.database import Database


@pytest.fixture
def queue(database: Database) -> clocked_queue:
    return clocked_queue(database)


class TestCheckGap:
    def test_the_first_checks_keep_the_base_gap(self) -> None:
        s = RuntimeSettings()
        assert check_gap_sec(0, s) == s.watch_job_min_gap_sec
        assert check_gap_sec(s.watch_backoff_free_checks - 1, s) == s.watch_job_min_gap_sec

    def test_the_gap_doubles_per_block_up_to_the_ceiling(self) -> None:
        s = config(
            watch_job_min_gap_sec=100.0, watch_backoff_free_checks=2,
            watch_backoff_block_checks=3, watch_backoff_max_multiplier=4.0,
        )
        assert [check_gap_sec(n, s) for n in (1, 2, 4, 5, 8, 50)] == [
            100.0, 200.0, 200.0, 400.0, 400.0, 400.0,
        ]

    def test_a_ceiling_below_one_never_shrinks_the_gap(self) -> None:
        s = config(watch_backoff_free_checks=0, watch_backoff_max_multiplier=0.5)
        assert check_gap_sec(3, s) == s.watch_job_min_gap_sec


class TestBackoffInRunner:
    def _run(self, queue: clocked_queue, calls: list[WatchJob], **cfg: Any) -> Any:
        def run_check(job: WatchJob, outcome: WatchOutcome):
            calls.append(job)
            return response(ok=True, body=f"아직 {WATCH_STILL_TAG}")

        return checker(
            queue=queue, run_check=run_check,
            config_value=config(
                watch_job_min_gap_sec=100.0, watch_backoff_free_checks=1,
                watch_backoff_block_checks=1, watch_backoff_max_multiplier=4.0,
                watch_job_max_age_sec=10**9, **cfg,
            ),
        )

    def test_an_undecided_watch_waits_for_its_backed_off_gap(self, queue: clocked_queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        calls: list[WatchJob] = []
        c = self._run(queue, calls)

        queue.clock_time["값"] += 100.0
        c.check_once()  # check 1 at the base gap
        queue.clock_time["값"] += 100.0
        c.check_once()  # needs 200 after one check: skipped
        assert len(calls) == 1
        queue.clock_time["값"] += 100.0
        c.check_once()
        assert len(calls) == 2

    def test_a_decided_exit_status_is_never_held_back(self, queue: clocked_queue) -> None:
        job_id = queue.enqueue("C1", "111.1", "배포 확인")
        for _ in range(5):
            queue.mark_checked(job_id, queue.clock_time["값"])
        calls: list[WatchJob] = []

        class decided:
            def read(self, run_id: str) -> WatchOutcome:
                return WatchOutcome.SUCCEEDED

            def launched(self, run_id: str) -> bool:
                return True

        def run_check(job: WatchJob, outcome: WatchOutcome):
            calls.append(job)
            return response(ok=True, body="끝났다")

        c = checker(
            queue=queue,
            run_check=run_check,
            judge=decided(),
            config_value=config(
                watch_job_min_gap_sec=100.0, watch_backoff_free_checks=1,
                watch_backoff_block_checks=1, watch_job_max_checks=99,
                watch_job_max_age_sec=10**9,
            ),
        )
        queue.clock_time["값"] += 100.0  # base gap only, far below the backed-off gap
        c.check_once()
        assert len(calls) == 1


class TestCheckModel:
    def _sent(self, tmp_path: Any, monkeypatch: Any, outcome: WatchOutcome, **settings: Any) -> Any:
        binary = tmp_path / "bin" / "fake-engine"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        profile = write_profile(
            tmp_path, settings=settings,
            primary_engine={"type": "claude", "binary": str(binary), "model": "claude-big"},
        )
        app = Application.from_profile(profile, client=FakeSlackClient())
        stub = _prompt_assembly_stub()
        monkeypatch.setattr(app, "_composer", lambda: stub)
        sent: list[Any] = []
        monkeypatch.setattr(EngineRunner, "run", lambda self, engine, request: sent.append(request))
        app._watch_run_check(WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None, trust=TrustLevel.OWNER,
        ), outcome)
        return sent[0]

    def test_an_undecided_check_runs_on_the_check_model(self, tmp_path: Any, monkeypatch: Any) -> None:
        request = self._sent(tmp_path, monkeypatch, WatchOutcome.NOT_LAUNCHED, watch_check_model="haiku")
        assert request.model == "haiku"

    def test_the_default_is_a_cheaper_model_than_the_requesters(self, tmp_path: Any, monkeypatch: Any) -> None:
        request = self._sent(tmp_path, monkeypatch, WatchOutcome.UNKNOWN)
        assert request.model == RuntimeSettings().watch_check_model != "claude-big"

    @pytest.mark.parametrize("outcome", [WatchOutcome.SUCCEEDED, WatchOutcome.FAILED])
    def test_the_report_turn_keeps_the_requesters_model(
        self, tmp_path: Any, monkeypatch: Any, outcome: WatchOutcome,
    ) -> None:
        assert self._sent(tmp_path, monkeypatch, outcome).model == "claude-big"

    def test_a_non_claude_primary_model_keeps_its_own_model(self, tmp_path: Any, monkeypatch: Any) -> None:
        binary = tmp_path / "bin" / "fake-engine"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        profile = write_profile(
            tmp_path, primary_engine={"type": "codex", "binary": str(binary), "model": "gpt-x"},
        )
        app = Application.from_profile(profile, client=FakeSlackClient())
        stub = _prompt_assembly_stub()
        monkeypatch.setattr(app, "_composer", lambda: stub)
        sent: list[Any] = []
        monkeypatch.setattr(EngineRunner, "run", lambda self, engine, request: sent.append(request))
        app._watch_run_check(WatchJob(
            id=1, channel="C1", thread_ts="1.1", condition="배포 확인",
            created_at=0.0, last_run=None, trust=TrustLevel.OWNER,
        ), WatchOutcome.UNKNOWN)
        assert sent[0].model == "gpt-x"

    def test_an_empty_setting_keeps_the_requesters_model(self, tmp_path: Any, monkeypatch: Any) -> None:
        request = self._sent(tmp_path, monkeypatch, WatchOutcome.UNKNOWN, watch_check_model="")
        assert request.model == "claude-big"
