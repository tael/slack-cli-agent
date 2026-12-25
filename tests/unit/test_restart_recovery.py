from __future__ import annotations

import json
import time
from pathlib import Path

from slack_cli_agent.reliability.outage import NetworkOutageEscalation, RealertGate
from slack_cli_agent.reliability.pending_report import (
    PendingWork,
    PendingWorkMarker,
    assemble_recovery_report,
)
from slack_cli_agent.reliability.restart import (
    ApplyRequestWriter,
    RestartLock,
    restart_confirmed,
    should_rollback,
)


class Clock:
    def __init__(self, value: float = 1000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class TestRestartRequestMarker:

    def test_leaves_timestamp_on_first_line(self, tmp_path: Path) -> None:
        path = tmp_path / "apply-request"
        writer = ApplyRequestWriter(path=path, now=lambda: 1234.0)

        writer.write()

        first_line = path.read_text(encoding="utf-8").splitlines()[0]
        assert first_line == "1234"

    def test_turn_identifier_on_second_line_means_only_that_request_skips_restart_wait(self, tmp_path: Path) -> None:
        path = tmp_path / "apply-request"
        writer = ApplyRequestWriter(path=path, now=lambda: 1234.0)

        writer.write(turn_id="T0912")

        lines = path.read_text(encoding="utf-8").splitlines()
        assert lines == ["1234", "T0912"]

    def test_no_turn_identifier_leaves_only_one_line(self, tmp_path: Path) -> None:
        path = tmp_path / "apply-request"
        writer = ApplyRequestWriter(path=path, now=lambda: 1234.0)

        writer.write()

        assert len(path.read_text(encoding="utf-8").splitlines()) == 1

    def test_makes_parent_directory_if_absent(self, tmp_path: Path) -> None:
        path = tmp_path / "없던" / "state" / "apply-request"
        writer = ApplyRequestWriter(path=path, now=lambda: 1.0)

        writer.write()

        assert path.exists()


class TestRestartLock:

    def test_first_acquire_succeeds(self, tmp_path: Path) -> None:
        lock = RestartLock(path=tmp_path / "apply.lock")
        assert lock.acquire() is True

    def test_fails_if_already_taken(self, tmp_path: Path) -> None:
        path = tmp_path / "apply.lock"
        first = RestartLock(path=path, now=lambda: 1000.0)
        first.acquire()

        later = RestartLock(path=path, now=lambda: 1000.0)
        assert later.acquire() is False

    def test_can_be_caught_again_after_releasing(self, tmp_path: Path) -> None:
        path = tmp_path / "apply.lock"
        lock = RestartLock(path=path)
        lock.acquire()

        lock.release()

        assert RestartLock(path=path).acquire() is True

    def test_a_stale_lock_is_cleared_and_taken_again(self, tmp_path: Path) -> None:
        path = tmp_path / "apply.lock"
        clock = Clock(0.0)
        RestartLock(path=path, now=clock, stale_after_sec=1200.0).acquire()

        clock.value = 1200.0
        later = RestartLock(path=path, now=clock, stale_after_sec=1200.0)
        assert later.acquire() is True

    def test_a_lock_that_is_not_stale_is_rejected_as_is(self, tmp_path: Path) -> None:
        path = tmp_path / "apply.lock"
        clock = Clock(0.0)
        RestartLock(path=path, now=clock, stale_after_sec=1200.0).acquire()

        clock.value = 500.0
        later = RestartLock(path=path, now=clock, stale_after_sec=1200.0)
        assert later.acquire() is False


class TestPidReplacementVerdict:
    """Alive is not the same as replaced: an unchanged PID must not count as a
    successful restart.
    """

    def test_success_if_new_pid_alive(self) -> None:
        assert restart_confirmed(pid_before="111", pid_after="222", alive=lambda pid: pid == "222") is True

    def test_unchanged_pid_is_failure(self) -> None:
        assert restart_confirmed(pid_before="111", pid_after="111", alive=lambda pid: True) is False

    def test_failure_if_new_pid_dead(self) -> None:
        assert restart_confirmed(pid_before="111", pid_after="222", alive=lambda pid: False) is False

    def test_empty_pid_file_is_failure(self) -> None:
        assert restart_confirmed(pid_before="111", pid_after=None, alive=lambda pid: True) is False

    def test_if_originally_down_only_newly_up_ones_matter(self) -> None:
        assert restart_confirmed(pid_before=None, pid_after="222", alive=lambda pid: True) is True


class TestRollbackBranch:

    def test_does_not_roll_back_when_restart_succeeds(self) -> None:
        assert should_rollback(restarted=True, process_running=True) is False

    def test_does_not_roll_back_if_failed_but_existing_process_is_alive(self) -> None:
        assert should_rollback(restarted=False, process_running=True) is False

    def test_rolls_back_if_failed_and_fully_down(self) -> None:
        assert should_rollback(restarted=False, process_running=False) is True


class TestNetworkOutageDiagnosticCaptureVerdict:

    def test_no_capture_before_capture_after_sec(self) -> None:
        escalation = NetworkOutageEscalation(capture_after_sec=180.0)
        assert escalation.needs_capture(elapsed_sec=100.0, already_captured=False) is False

    def test_first_capture_once_past_capture_after_sec(self) -> None:
        escalation = NetworkOutageEscalation(capture_after_sec=180.0)
        assert escalation.needs_capture(elapsed_sec=180.0, already_captured=False) is True

    def test_does_not_recapture_before_recapture_interval_if_already_captured(self) -> None:
        escalation = NetworkOutageEscalation(capture_after_sec=180.0, recapture_interval_sec=3600.0)
        assert (
            escalation.needs_capture(elapsed_sec=1000.0, already_captured=True, since_last_capture_sec=100.0) is False
        )

    def test_capture_again_after_the_recapture_interval_elapses(self) -> None:
        escalation = NetworkOutageEscalation(capture_after_sec=180.0, recapture_interval_sec=3600.0)
        assert (
            escalation.needs_capture(elapsed_sec=4000.0, already_captured=True, since_last_capture_sec=3600.0) is True
        )


class TestRepeatedFailureRenotification:
    """Alerting every cycle would repeat the same message while auto-recovery runs."""

    def test_first_one_is_notified_immediately(self) -> None:
        gate = RealertGate(interval_sec=3600.0)
        assert gate.due(now=1000.0) is True

    def test_does_not_notify_again_right_after_notifying(self) -> None:
        gate = RealertGate(interval_sec=3600.0)
        gate.mark_alerted(now=1000.0)
        assert gate.due(now=1500.0) is False

    def test_after_the_interval_it_notifies_again(self) -> None:
        gate = RealertGate(interval_sec=3600.0)
        gate.mark_alerted(now=1000.0)
        assert gate.due(now=1000.0 + 3600.0) is True

    def test_after_recovery_reverts_and_notifies_immediately_at_next_outage(self) -> None:
        gate = RealertGate(interval_sec=3600.0)
        gate.mark_alerted(now=1000.0)
        gate.reset()
        assert gate.due(now=1500.0) is True


class TestIncompleteJobMarker:

    def test_peek_is_none_when_there_is_no_marker(self, tmp_path: Path) -> None:
        marker = PendingWorkMarker(path=tmp_path / "pending-work.json")
        assert marker.peek() is None

    def test_content_is_readable_after_start(self, tmp_path: Path) -> None:
        marker = PendingWorkMarker(path=tmp_path / "pending-work.json", now=lambda: 500.0)

        marker.start("배포 스크립트 점검")

        pending = marker.peek()
        assert pending == PendingWork(description="배포 스크립트 점검", started_at=500.0)

    def test_once_finished_it_is_cleared_so_peek_is_none_again(self, tmp_path: Path) -> None:
        marker = PendingWorkMarker(path=tmp_path / "pending-work.json")
        marker.start("어떤 작업")

        marker.clear()

        assert marker.peek() is None

    def test_a_broken_file_is_treated_as_absent(self, tmp_path: Path) -> None:
        path = tmp_path / "pending-work.json"
        path.write_text("{ 이것은 JSON 이 아니다")
        marker = PendingWorkMarker(path=path)

        assert marker.peek() is None

    def test_makes_parent_directory_if_absent(self, tmp_path: Path) -> None:
        path = tmp_path / "없던" / "디렉터리" / "pending-work.json"
        marker = PendingWorkMarker(path=path)

        marker.start("작업")

        assert path.exists()


class TestRecoveryReportAssembly:
    """The restart reason alone hides interrupted jobs and network outage periods;
    both appear in the report when present.
    """

    def test_single_line_if_only_reason(self) -> None:
        text = assemble_recovery_report(reason="소켓 오류 9건", now=1000.0)
        assert text == "- 사유 : 소켓 오류 9건"

    def test_an_interrupted_job_is_carried_together_with_the_elapsed_portion(self) -> None:
        pending = PendingWork(description="배포 스크립트 점검", started_at=1000.0 - 120.0)

        text = assemble_recovery_report(reason="자동 재기동", now=1000.0, pending=pending)

        assert "배포 스크립트 점검" in text
        assert "2분" in text

    def test_the_network_outage_period_is_also_included(self) -> None:
        text = assemble_recovery_report(reason="DNS 장애", now=1000.0, network_outage_sec=600.0)
        assert "10분" in text

    def test_if_both_exist_both_are_loaded(self) -> None:
        pending = PendingWork(description="배포 점검", started_at=1000.0 - 60.0)

        text = assemble_recovery_report(reason="네트워크 장애", now=1000.0, pending=pending, network_outage_sec=900.0)

        assert "배포 점검" in text
        assert "15분" in text


class TestRestartFlowIntegration:

    def test_from_marker_to_report_on_restart_success(self, tmp_path: Path) -> None:
        req_path = tmp_path / "apply-request"
        writer = ApplyRequestWriter(path=req_path, now=lambda: 1000.0)
        writer.write(turn_id="T1")
        assert req_path.exists()

        confirmed = restart_confirmed(pid_before="100", pid_after="200", alive=lambda pid: True)
        assert confirmed is True
        assert should_rollback(restarted=confirmed, process_running=True) is False

        report = assemble_recovery_report(reason="코드 적용", now=1050.0)
        assert "코드 적용" in report

    def test_rolls_back_when_restart_fails_and_goes_fully_down(self) -> None:
        confirmed = restart_confirmed(pid_before="100", pid_after=None, alive=lambda pid: False)
        assert confirmed is False
        assert should_rollback(restarted=confirmed, process_running=False) is True


def test_pending_work_and_json_serialization_are_compatible(tmp_path: Path) -> None:
    path = tmp_path / "pending-work.json"
    marker = PendingWorkMarker(path=path, now=lambda: 42.0)
    marker.start("점검")

    raw = json.loads(path.read_text())

    assert raw == {"description": "점검", "started_at": 42.0}


class TestRestartRequestReading:

    def test_splits_the_turn_on_the_second_line_into_channel_and_ts(self) -> None:
        from slack_cli_agent.reliability.restart import ApplyRequest

        req = ApplyRequest.parse("1000\nC1:5.0\n")
        assert req is not None and req.requested_at == 1000.0
        assert req.requester() == ("C1", "5.0")

    def test_unknown_or_blank_turn_has_no_requester(self) -> None:
        from slack_cli_agent.reliability.restart import ApplyRequest

        assert ApplyRequest.parse("1000\nunknown\n").requester() is None  # type: ignore[union-attr]
        assert ApplyRequest.parse("1000\n").requester() is None  # type: ignore[union-attr]

    def test_first_line_not_a_clock_time_is_not_a_request(self) -> None:
        from slack_cli_agent.reliability.restart import ApplyRequest

        assert ApplyRequest.parse("") is None
        assert ApplyRequest.parse("abc\nC1:5.0\n") is None

    def test_ignores_marker_left_before_startup(self, tmp_path: Path) -> None:
        from slack_cli_agent.reliability.restart import ApplyRequestWatch

        req_path = tmp_path / "apply-request"
        ApplyRequestWriter(path=req_path, now=lambda: 999.0).write("C1:5.0")
        watch = ApplyRequestWatch(paths=[req_path], started_at=1000.5)
        assert watch.pending() is None
        ApplyRequestWriter(path=req_path, now=lambda: 1000.9).write("C1:5.0")
        assert watch.pending() is not None

    def test_marker_picked_up_by_the_watcher_is_also_seen_as_a_request(self, tmp_path: Path) -> None:
        from slack_cli_agent.reliability.restart import ApplyRequestWatch

        running = tmp_path / "apply-running"
        ApplyRequestWriter(path=running, now=lambda: 2000.0).write()
        watch = ApplyRequestWatch(paths=[tmp_path / "apply-request", running], started_at=1000.0)
        assert watch.pending() is not None


def _now() -> float:
    return float(int(time.time()))


def _steps(n: int):
    count = {"n": 0}

    def should_stop() -> bool:
        count["n"] += 1
        return count["n"] > n

    return should_stop


def _until(done):
    return lambda: bool(done())


class TestRestartRequestWorkerGrace:
    """With an apply-request marker the worker takes no new job and waits for the
    watchdog's TERM. A turn that left the marker is not re-run on the next start.
    """

    def _worker(self, database, handler, request_box: list, max_concurrent: int = 2, **kw):
        from test_worker import make_worker

        from slack_cli_agent.config.settings import RuntimeSettings

        worker, queue, client = make_worker(
            database=database,
            handler=handler,
            settings=RuntimeSettings(
                heartbeat_interval_sec=0.01, max_concurrent=max_concurrent,
                queue_idle_sleep_sec=0.01, shutdown_grace_sec=3.0,
            ),
            sleep=time.sleep,
        )
        kw.setdefault("requester_grace_sec", 0.1)
        worker.watch_restart_requests(lambda: request_box[0] if request_box else None, **kw)
        return worker, queue, client

    def test_with_a_marker_it_neither_picks_a_new_job_nor_exits_on_its_own(self, database) -> None:
        from test_worker import FakeHandler, ctx

        from slack_cli_agent.reliability.restart import ApplyRequest

        for slots in (1, 2):
            handler = FakeHandler()
            worker, queue, _ = self._worker(
                database, handler, [ApplyRequest(requested_at=_now())], max_concurrent=slots
            )
            queue.enqueue(ctx(f"{slots}.0", thread=f"t{slots}"))
            stop = _steps(6)
            worker.run_forever(stop)
            assert handler.received == []
            assert stop() is True
            assert f"{slots}.0" in [j.context.ts for j in queue.pending()]
            assert not hasattr(worker, "exit_code")

    def test_picks_up_again_when_the_marker_disappears(self, database) -> None:
        from test_worker import FakeHandler, ctx

        from slack_cli_agent.reliability.restart import ApplyRequest

        handler = FakeHandler()
        box: list = [ApplyRequest(requested_at=_now())]
        worker, queue, _ = self._worker(database, handler, box)
        queue.enqueue(ctx("1.0", thread="t1"))
        assert worker.holding_claims()
        box.clear()
        worker.run_forever(_until(lambda: handler.received))
        assert [c.ts for c in handler.received] == ["1.0"]

    def test_marker_nobody_picks_up_is_picked_up_again_after_hold_limit(self, database) -> None:
        from test_worker import FakeHandler, ctx

        from slack_cli_agent.reliability.restart import ApplyRequest

        handler = FakeHandler()
        box: list = [ApplyRequest(requested_at=_now())]
        worker, queue, _ = self._worker(database, handler, box, hold_max_sec=0.1)
        queue.enqueue(ctx("1.0", thread="t1"))
        worker.run_forever(_until(lambda: handler.received))
        assert [c.ts for c in handler.received] == ["1.0"]

    def test_giving_up_when_nobody_picks_up_invokes_giving_up_callback_once(self, database) -> None:
        from test_worker import FakeHandler, ctx

        from slack_cli_agent.reliability.restart import ApplyRequest

        invoked: list[ApplyRequest] = []
        request = ApplyRequest(requested_at=_now(), turn_id="C1:1.0")
        worker, queue, _ = self._worker(
            database, FakeHandler(), [request], hold_max_sec=0.1, on_abandoned=invoked.append
        )
        queue.enqueue(ctx("1.0", thread="t1"))
        worker.run_forever(_until(lambda: invoked))
        for _ in range(3):
            worker.holding_claims()
        assert invoked == [request]

    def test_job_is_picked_up_again_even_if_the_giving_up_callback_blows_up(self, database) -> None:
        from test_worker import FakeHandler, ctx

        from slack_cli_agent.reliability.restart import ApplyRequest

        def raised(request: ApplyRequest) -> None:
            raise RuntimeError("slack down")

        handler = FakeHandler()
        worker, queue, _ = self._worker(
            database, handler, [ApplyRequest(requested_at=_now())],
            hold_max_sec=0.1, on_abandoned=raised,
        )
        queue.enqueue(ctx("1.0", thread="t1"))
        worker.run_forever(_until(lambda: handler.received))
        assert [c.ts for c in handler.received] == ["1.0"]

    def test_marker_made_while_slots_were_full_does_not_put_new_job_in_empty_slot(self, database) -> None:
        import threading

        from test_worker import ctx

        from slack_cli_agent.core.ports import HandleOutcome
        from slack_cli_agent.reliability.restart import ApplyRequest

        box: list = []
        start: list[str] = []
        unpacking = threading.Event()
        holder: dict = {}

        class blocking_handler:
            def handle(self, context):
                start.append(context.ts)
                if context.ts == "1.0":
                    # Bounded: if the second request thread dies before handle(),
                    # an open-ended wait holds this test until the suite timeout.
                    deadline = time.monotonic() + 10
                    while len(start) < 2:
                        if time.monotonic() > deadline:
                            holder["stalled"] = True
                            return HandleOutcome(ok=True)
                        time.sleep(0.01)
                    box.append(ApplyRequest(requested_at=_now()))
                    holder["queue"].enqueue(ctx("3.0", thread="t3"))
                    return HandleOutcome(ok=True)
                unpacking.wait(timeout=5)
                return HandleOutcome(ok=True)

        worker, queue, _ = self._worker(database, blocking_handler(), box)
        holder["queue"] = queue
        queue.enqueue(ctx("1.0", thread="t1"))
        queue.enqueue(ctx("2.0", thread="t2"))
        threading.Timer(0.1, unpacking.set).start()
        after_release = {"n": 0}

        def should_stop() -> bool:
            if unpacking.is_set():
                after_release["n"] += 1
            return after_release["n"] > 10

        worker.run_forever(should_stop)
        assert not holder.get("stalled"), f"두 번째 요청이 10초 안에 handle 에 들어오지 않았다 : 시작 {start}"
        assert sorted(start) == ["1.0", "2.0"]
        assert [j.context.ts for j in queue.pending()] == ["3.0"]

    def test_on_shutdown_jobs_other_than_the_requesting_turn_are_waited_for_until_the_end(self, database) -> None:
        from test_worker import ctx

        from slack_cli_agent.core.ports import HandleOutcome
        from slack_cli_agent.reliability.restart import ApplyRequest

        box: list = [ApplyRequest(requested_at=_now() + 10, turn_id="C1:9.0")]
        deadline: list[str] = []

        class slow_handler:
            def handle(self, context):
                time.sleep(0.5)
                deadline.append(context.ts)
                return HandleOutcome(ok=True)

        worker, queue, _ = self._worker(database, slow_handler(), [])
        queue.enqueue(ctx("1.0", thread="t1"))
        progress = {"n": 0}

        def should_stop() -> bool:
            progress["n"] += 1
            if progress["n"] == 3:
                worker._restart_request = lambda: box[0]
                return True
            return False

        worker.run_forever(should_stop)
        assert deadline == ["1.0"]

    def test_requested_turn_does_not_wait_after_grace_and_is_not_rerun(self, database) -> None:
        from test_worker import BlockingHandler, ctx

        from slack_cli_agent.reliability.restart import ApplyRequest

        handler = BlockingHandler()
        box: list = []
        worker, queue, client = self._worker(database, handler, box)
        queue.enqueue(ctx("5.0", thread="t5"))

        def should_stop() -> bool:
            if handler.entered_event.is_set():
                if not box:
                    box.append(ApplyRequest(requested_at=_now(), turn_id="C1:5.0"))
                return True
            return False

        try:
            start = time.monotonic()
            worker.run_forever(should_stop)
            assert time.monotonic() - start < 2.0
            assert worker.restart_requester_discount(0.0) == 0
            assert worker.restart_requester_discount(0.1) == 1
            box.clear()
            assert worker.restart_requester_discount(0.1) == 1
            worker.shutdown()
            assert queue.pending() == []
            assert ("add", "C1", "5.0", "hourglass") not in client.calls
        finally:
            handler.release()

    def _requester_verdict(self, database, request, requester_ok=None) -> tuple[int, list]:
        from test_worker import BlockingHandler, ctx

        handler = BlockingHandler()
        box: list = []
        kw = {"requester_ok": requester_ok} if requester_ok else {}
        worker, queue, _ = self._worker(database, handler, box, **kw)
        queue.enqueue(ctx("7.0", thread="t7"))
        try:
            def should_stop() -> bool:
                if handler.entered_event.is_set():
                    box.append(request)
                    return True
                return False

            worker._requester_grace_sec = 0.0
            discount = None
            import threading

            t = threading.Thread(target=worker.run_forever, args=(should_stop,), daemon=True)
            t.start()
            handler.entered_event.wait(timeout=2)
            t.join(timeout=0.2)
            discount = worker.restart_requester_discount(1.0)
            worker.shutdown()
            return discount, [j.context.ts for j in queue.pending()]
        finally:
            handler.release()

    def test_job_started_later_than_the_marker_is_not_seen_as_the_requester(self, database) -> None:
        from slack_cli_agent.reliability.restart import ApplyRequest

        discount, pending = self._requester_verdict(
            database, ApplyRequest(requested_at=_now() - 100, turn_id="C1:7.0")
        )
        assert discount == 0
        assert pending == ["7.0"]

    def test_failing_requester_allowance_condition_is_not_seen_as_requester(self, database) -> None:
        from slack_cli_agent.reliability.restart import ApplyRequest

        request = ApplyRequest(requested_at=_now() + 10, turn_id="C1:7.0")
        discount, pending = self._requester_verdict(
            database, request, requester_ok=lambda c: c.user == "U_OWNER"
        )
        assert discount == 0
        assert pending == ["7.0"]
        discount, pending = self._requester_verdict(
            database, request, requester_ok=lambda c: c.user == "U1"
        )
        assert discount == 1
        assert pending == []

    def test_leaves_record_when_cutting_requester_turn(self, database, caplog) -> None:
        """A cut requester turn is neither posted nor requeued; without a log the lost
        answer cannot be found later.
        """
        import logging

        from slack_cli_agent.reliability.restart import ApplyRequest

        with caplog.at_level(logging.WARNING):
            discount, pending = self._requester_verdict(
                database, ApplyRequest(requested_at=_now() + 10, turn_id="C1:7.0")
            )
        assert discount == 1
        assert pending == []
        assert "답 게시 확인 없이 종료 처리한다" in caplog.text

    def test_requester_grace_is_shorter_than_termination_grace_and_long_enough_to_write_response(self) -> None:
        from slack_cli_agent.config.settings import RuntimeSettings
        from slack_cli_agent.reliability.restart import APPLY_REQUESTER_GRACE_SEC

        assert APPLY_REQUESTER_GRACE_SEC >= 120
        assert RuntimeSettings().shutdown_grace_sec > APPLY_REQUESTER_GRACE_SEC

    def test_main_thread_signal_while_holding_lock_does_not_stall_deduction_verdict(self, database) -> None:
        import threading

        from test_worker import make_worker

        from slack_cli_agent.reliability.restart import ApplyRequest

        worker, _q, _c = make_worker(database=database)
        worker.watch_restart_requests(
            lambda: ApplyRequest(requested_at=_now(), turn_id="C1:5.0"),
            requester_grace_sec=0.0,
        )
        result: list[int] = []

        def signal_handler_mimic() -> None:
            with worker._lock:
                result.append(worker.restart_requester_discount(1.0))

        t = threading.Thread(target=signal_handler_mimic, daemon=True)
        t.start()
        t.join(timeout=2)
        assert not t.is_alive(), "처리기가 자기 스레드가 쥔 잠금을 기다리며 멈췄다"
        assert result == [0]

    def test_without_injection_there_is_neither_deferral_nor_deduction(self, database) -> None:
        from test_worker import make_worker

        worker, _q, _c = make_worker(database=database)
        assert worker.holding_claims() is False
        assert worker.restart_requester_discount(100.0) == 0


def test_the_shutdown_standby_counts_excluding_the_requesting_turn() -> None:
    from slack_cli_agent.core.lifecycle import GracefulShutdown, InflightCounter

    counter = InflightCounter()
    counter.enter()
    waits: list[float] = []
    done: list[bool] = []
    shutdown = GracefulShutdown(
        counter,
        330,
        signal_register=lambda s, h: None,
        sleep_fn=waits.append,
        discount=lambda waited: 1 if waited >= 30 else 0,
        on_shutdown_complete=lambda: done.append(True),
    )
    shutdown.trigger()
    assert sum(waits) == 30
    assert done == [True]


class TestRestartRequestWiring:

    def test_pipeline_carries_turn_identifier_in_engine_environment(self, tmp_path: Path) -> None:
        from pipeline_builders import build_pipeline, make_ctx, ok_response

        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        context = make_ctx(channel="C1")
        pipeline.handle(context)

        env = deps["runner"].calls[0].engine_env
        assert env["TURN_ID"] == f"C1:{context.ts}"

    def test_pipeline_carries_request_received_time_in_engine_environment(self, tmp_path: Path) -> None:
        from pipeline_builders import build_pipeline, make_ctx, ok_response

        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path, now=lambda: 1234.5678)
        pipeline.handle(make_ctx(channel="C1"))

        env = deps["runner"].calls[0].engine_env
        assert env["SCA_REQUEST_RECEIVED_AT"] == "1234.568"

    def test_claude_policy_passes_request_received_time_to_child(self) -> None:
        from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy

        env = ClaudeEnvironmentPolicy("test").build({"PATH": "/bin", "SCA_REQUEST_RECEIVED_AT": "1000.000"})
        assert env["SCA_REQUEST_RECEIVED_AT"] == "1000.000"
        assert "SCA_REQUEST_RECEIVED_AT" not in ClaudeEnvironmentPolicy("test").build({"PATH": "/bin"})
        trace = "ab" * 16
        assert ClaudeEnvironmentPolicy("test").build({"PATH": "/bin", "SCA_LANGFUSE_TRACE_ID": trace})[
            "SCA_LANGFUSE_TRACE_ID"
        ] == trace

    def test_all_three_engines_pass_turn_id_to_child(self) -> None:
        from slack_cli_agent.engine.environment import (
            ClaudeEnvironmentPolicy,
            CodexEnvironmentPolicy,
            GeminiEnvironmentPolicy,
        )

        for policy in (ClaudeEnvironmentPolicy, CodexEnvironmentPolicy, GeminiEnvironmentPolicy):
            env = policy("test").build({"PATH": "/bin", "TURN_ID": "C1:5.0"})
            assert env["TURN_ID"] == "C1:5.0", policy.__name__
            assert "TURN_ID" not in policy("test").build({"PATH": "/bin"})

    def test_restart_guidance_has_second_line_form(self, monkeypatch) -> None:
        from slack_cli_agent.guard.pretool import restart_guard

        monkeypatch.setenv("RESTART_GUARD_MARKER", "/x/apply-request")
        hint = restart_guard._marker_hint()
        assert '"$TURN_ID"' in hint and "/x/apply-request" in hint

    def test_during_a_hold_the_watch_check_does_not_run(self, tmp_path: Path, monkeypatch) -> None:
        from test_application import FakeSlackClient, write_profile

        from slack_cli_agent.core.application import Application

        app = Application.from_profile(write_profile(tmp_path), client=FakeSlackClient())
        checks: list[int] = []
        monkeypatch.setattr(
            type(app.watch_checker()), "check_once", lambda self, hold: checks.append(1)
        )
        deferral = {"on": True}
        runner = app.watch_runner(hold=lambda: deferral["on"])
        runner._task()
        assert checks == []
        deferral["on"] = False
        runner._task()
        assert checks == [1]
