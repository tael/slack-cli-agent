"""Contract for socket reconnect transitions triggering catch-up.

Ingress and worker are separate processes, so socket state reaches the worker only through the connection generation
in the ledger; that path is pinned here without starting processes.
"""

from __future__ import annotations

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.reliability.connection import (
    ConnectionCatchupCoordinator,
    ConnectionKind,
)
from slack_cli_agent.storage.connection_epochs import SqliteConnectionEpochs


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def ledger(database, clock) -> SqliteConnectionEpochs:
    return SqliteConnectionEpochs(database, now=clock, heartbeat_sec=0.0)


class TestConnectionGenerationRecord:
    def test_initial_connection_leaves_generation_1(self, ledger, clock):
        ledger.record_connection(ConnectionKind.INITIAL)
        assert [e.generation for e in ledger.pending()] == [1]

    def test_generation_increases_on_each_reconnection(self, ledger, clock):
        ledger.record_connection(ConnectionKind.INITIAL)
        clock.now = 1100.0
        ledger.record_connection(ConnectionKind.RECONNECT)
        assert [e.generation for e in ledger.pending()] == [1, 2]

    def test_gap_start_is_last_alive_time(self, ledger, clock):
        ledger.record_connection(ConnectionKind.INITIAL)
        clock.now = 1050.0
        ledger.note_alive()
        clock.now = 1200.0
        ledger.record_connection(ConnectionKind.RECONNECT)

        new_generation = ledger.pending()[-1]
        assert new_generation.gap_started_at == 1050.0
        assert new_generation.connected_at == 1200.0

    def test_uses_connection_time_as_gap_start_without_record(self, ledger, clock):
        ledger.record_connection(ConnectionKind.INITIAL)
        assert ledger.pending()[0].gap_started_at == 1000.0

    def test_the_last_survival_clock_time_remains_even_if_intake_is_force_terminated(self, database, clock):
        first_round = SqliteConnectionEpochs(database, now=clock, heartbeat_sec=0.0)
        first_round.record_connection(ConnectionKind.INITIAL)
        clock.now = 1080.0
        first_round.note_alive()

        clock.now = 1500.0
        new_round = SqliteConnectionEpochs(database, now=clock, heartbeat_sec=0.0)
        new_round.record_connection(ConnectionKind.INITIAL)

        assert new_round.pending()[-1].gap_started_at == 1080.0


class TestClaim:
    def test_runs_once_even_with_multiple_workers(self, database, clock):
        ledger = SqliteConnectionEpochs(database, now=clock, heartbeat_sec=0.0)
        ledger.record_connection(ConnectionKind.INITIAL)

        one = SqliteConnectionEpochs(database, now=clock, heartbeat_sec=0.0)
        pair_connection = SqliteConnectionEpochs(database, now=clock, heartbeat_sec=0.0)
        first_occupancy = one.claim("w1", lease_sec=60.0)
        second_occupancy = pair_connection.claim("w2", lease_sec=60.0)

        assert first_occupancy is not None
        assert second_occupancy is None

    def test_it_merges_the_unprocessed_generations_into_one_interval(self, ledger, clock):
        ledger.record_connection(ConnectionKind.INITIAL)
        clock.now = 1300.0
        ledger.record_connection(ConnectionKind.RECONNECT)

        occupancy = ledger.claim("w1", lease_sec=60.0)
        assert occupancy is not None
        assert occupancy.generations == (1, 2)
        assert occupancy.gap_started_at == 1000.0
        assert occupancy.connected_at == 1300.0

    def test_after_done_is_not_occupied_again(self, ledger):
        ledger.record_connection(ConnectionKind.INITIAL)
        occupancy = ledger.claim("w1", lease_sec=60.0)
        assert occupancy is not None
        ledger.complete(occupancy.generations)
        assert ledger.claim("w1", lease_sec=60.0) is None

    def test_other_worker_picks_again_when_lease_expires(self, ledger, clock):
        ledger.record_connection(ConnectionKind.INITIAL)
        ledger.claim("w1", lease_sec=60.0)

        clock.now = 1030.0
        assert ledger.claim("w2", lease_sec=60.0) is None

        clock.now = 1061.0
        again = ledger.claim("w2", lease_sec=60.0)
        assert again is not None
        assert again.generations == (1,)

    def test_when_given_back_it_is_picked_up_again_immediately(self, ledger):
        ledger.record_connection(ConnectionKind.INITIAL)
        occupancy = ledger.claim("w1", lease_sec=60.0)
        assert occupancy is not None
        ledger.release(occupancy.generations)
        assert ledger.claim("w2", lease_sec=60.0) is not None

    def test_with_nothing_remaining_there_is_no_occupancy(self, ledger):
        assert ledger.claim("w1", lease_sec=60.0) is None


class FakeCatchup:
    def __init__(self) -> None:
        self.windows: list[float] = []

    def __call__(self, window: float) -> int:
        self.windows.append(window)
        return 0


class TestMentionHeldByGrace:
    def test_a_mention_just_before_reconnect_is_queued_once_after_the_grace(self, database, ledger, clock):
        from identity_support import fake_identity
        from test_reliability import FakeHistoryReader
        from test_worker import make_worker

        from slack_cli_agent.observability.notices import NoticeCatalog
        from slack_cli_agent.reliability.catchup import CatchupService
        from slack_cli_agent.slack.gate import ResponseGate

        clock.now = 100_000.0
        settings = RuntimeSettings(catchup_grace_sec=120)
        service = CatchupService(
            history=FakeHistoryReader(history={"C1": [{"ts": "99990.0", "user": "U1", "text": "<@U_BOT> 질문"}]}),
            gate=ResponseGate(),
            notices=NoticeCatalog(),
            settings=settings,
            identity=fake_identity(user_id="U_BOT", bot_id="B123"),
            now=clock,
            started_at=0.0,
        )
        worker, queue, _client = make_worker(database=database, catchup=service, settings=settings)
        coordinator = ConnectionCatchupCoordinator(
            store=ledger,
            catch_up=lambda window: worker.catch_up(["C1"], window_sec=window),
            settings=settings,
            owner="w1",
            now=clock,
        )
        ledger.record_connection(ConnectionKind.RECONNECT)

        coordinator.tick()
        assert queue.pending() == []
        clock.now = 100_119.0
        coordinator.tick()
        assert queue.pending() == []

        for later in (100_130.0, 100_800.0):
            clock.now = later
            coordinator.tick()
        assert [job.context.ts for job in queue.pending()] == ["99990.0"]
        assert ledger.pending() == []


class TestCoordinator:
    def coordinator(self, ledger, clock, catchup, **config) -> ConnectionCatchupCoordinator:
        return ConnectionCatchupCoordinator(
            store=ledger,
            catch_up=catchup,
            settings=RuntimeSettings(**config),
            owner="w1",
            now=clock,
        )

    def test_connection_record_present_calls_catchup(self, ledger, clock):
        catchup = FakeCatchup()
        ledger.record_connection(ConnectionKind.INITIAL)
        self.coordinator(ledger, clock, catchup).tick()
        assert len(catchup.windows) == 1

    def test_does_not_call_without_record(self, ledger, clock):
        catchup = FakeCatchup()
        self.coordinator(ledger, clock, catchup).tick()
        assert catchup.windows == []

    def test_same_generation_is_not_called_twice(self, ledger, clock):
        catchup = FakeCatchup()
        ledger.record_connection(ConnectionKind.INITIAL)
        coordinator = self.coordinator(ledger, clock, catchup)
        coordinator.tick()
        coordinator.tick()
        assert len(catchup.windows) == 1

    def test_runs_once_even_if_two_workers_look_at_same_ledger(self, database, clock):
        catchup = FakeCatchup()
        SqliteConnectionEpochs(database, now=clock, heartbeat_sec=0.0).record_connection(
            ConnectionKind.INITIAL
        )
        for owner in ("w1", "w2"):
            ConnectionCatchupCoordinator(
                store=SqliteConnectionEpochs(database, now=clock, heartbeat_sec=0.0),
                catch_up=catchup,
                settings=RuntimeSettings(),
                owner=owner,
            ).tick()
        assert len(catchup.windows) == 1

    def test_gap_shorter_than_default_window_uses_default_window(self, ledger, clock):
        catchup = FakeCatchup()
        ledger.record_connection(ConnectionKind.INITIAL)
        self.coordinator(ledger, clock, catchup, catchup_window_sec=7200).tick()
        assert catchup.windows == [7200]

    def test_long_gap_widens_by_adding_grace_to_that_gap(self, ledger, clock):
        catchup = FakeCatchup()
        ledger.record_connection(ConnectionKind.INITIAL)
        clock.now = 1000.0 + 10000.0
        ledger.record_connection(ConnectionKind.RECONNECT)
        self.coordinator(
            ledger, clock, catchup, catchup_window_sec=7200, catchup_grace_sec=120
        ).tick()
        assert catchup.windows == [10120]

    def test_the_window_does_not_exceed_the_maximum(self, ledger, clock):
        catchup = FakeCatchup()
        ledger.record_connection(ConnectionKind.INITIAL)
        clock.now = 1000.0 + 999999.0
        ledger.record_connection(ConnectionKind.RECONNECT)
        self.coordinator(ledger, clock, catchup, catchup_max_window_sec=86400).tick()
        assert catchup.windows == [86400]

    def test_failed_catchup_returns_it_and_runs_again_next_time(self, ledger, clock):
        ledger.record_connection(ConnectionKind.INITIAL)

        def raises(window: float) -> int:
            raise RuntimeError("history 읽기 실패")

        coordinator = self.coordinator(ledger, clock, raises)
        with pytest.raises(RuntimeError):
            coordinator.tick()

        catchup = FakeCatchup()
        self.coordinator(ledger, clock, catchup).tick()
        assert len(catchup.windows) == 1


class FakeRecorder:
    def __init__(self) -> None:
        self.connection: list[ConnectionKind] = []
        self.survival = 0

    def record_connection(self, kind: ConnectionKind):
        self.connection.append(kind)

    def note_alive(self) -> None:
        self.survival += 1


class TestGatewayWiring:
    def gateway(self, recorder):
        from slack_cli_agent.slack.gateway import SlackGateway

        class quiet_client:
            def auth_test(self):
                return {"team": "t", "user": "u"}

        return SlackGateway(quiet_client(), epoch_recorder=recorder)

    def test_first_attach_is_recorded_as_initial_connection(self):
        recorder = FakeRecorder()
        self.gateway(recorder).observe_connection(True)
        assert recorder.connection == [ConnectionKind.INITIAL]

    def test_a_drop_followed_by_reattach_is_recorded_as_a_reconnect(self):
        recorder = FakeRecorder()
        gw = self.gateway(recorder)
        gw.observe_connection(True)
        gw.observe_connection(False)
        gw.observe_connection(True)
        assert recorder.connection == [ConnectionKind.INITIAL, ConnectionKind.RECONNECT]

    def test_does_not_make_more_generations_while_attached(self):
        recorder = FakeRecorder()
        gw = self.gateway(recorder)
        for _ in range(5):
            gw.observe_connection(True)
        assert recorder.connection == [ConnectionKind.INITIAL]

    def test_leaves_survival_while_attached(self):
        recorder = FakeRecorder()
        gw = self.gateway(recorder)
        gw.observe_connection(True)
        gw.observe_connection(True)
        gw.observe_connection(True)
        assert recorder.survival == 2

    def test_leaves_no_survival_record_while_disconnected(self):
        recorder = FakeRecorder()
        gw = self.gateway(recorder)
        gw.observe_connection(False)
        assert recorder.survival == 0

    def test_observation_does_not_blow_up_without_recorder(self):
        from slack_cli_agent.slack.gateway import SlackGateway

        class quiet_client:
            def auth_test(self):
                return {}

        SlackGateway(quiet_client()).observe_connection(True)


@pytest.fixture
def app(tmp_path):
    from test_application import FakeSlackClient, write_profile

    from slack_cli_agent.core.application import Application

    return Application(write_profile(tmp_path), FakeSlackClient())


class Test_assembly:
    def test_the_recorder_is_attached_to_the_intake_gateway(self, app):
        assert app.gateway()._epoch_recorder is app.connection_epochs()

    def test_worker_service_has_connection_catchup(self, app):
        assert "connection_catchup" in app.worker_services(app.worker()).runner_names

    def test_connection_catchup_runner_calls_coordinator(self, app):
        record = []
        coordinator = app.connection_catchup_coordinator(app.worker())
        coordinator._catch_up = lambda window: record.append(window)
        app.connection_epochs().record_connection(ConnectionKind.INITIAL)
        coordinator.tick()
        assert len(record) == 1


class TestTimeReference:
    """The ledger is read across process boundaries. A monotonic clock has a different origin per process, which makes
    gap arithmetic meaningless; Application's default clock is time.monotonic, so injecting it as is would cause that.
    """

    def test_ledger_uses_wall_clock(self, app):
        import time

        ledger = app.connection_epochs()
        ledger.record_connection(ConnectionKind.INITIAL)
        record = ledger.pending()[0].connected_at
        assert abs(record - time.time()) < 5.0


class TestFinishedGenerationCleanup:
    """purge_done must be called, otherwise the ledger grows without bound."""

    def one_generation(self, ledger, clock, at: float) -> None:
        clock.now = at
        generation = ledger.record_connection(ConnectionKind.RECONNECT)
        ledger.claim("worker", lease_sec=60.0)
        ledger.complete((generation.generation,))

    def test_finished_generation_past_retention_is_deleted(self, ledger, clock):
        self.one_generation(ledger, clock, 1000.0)
        self.one_generation(ledger, clock, 1500.0)
        self.one_generation(ledger, clock, 3000.0)
        erased_count = ledger.purge_done(older_than=2000.0)
        assert erased_count == 2
        assert ledger.reconnect_timestamps() == (3000.0,)

    def test_latest_generation_survives_purge_and_keeps_gap(self, ledger, clock):
        day = 86400.0
        self.one_generation(ledger, clock, 1000.0)
        clock.now = 1000.0 + 10 * day
        assert ledger.purge_done(older_than=clock.now - 7 * day) == 0
        ledger.note_alive()
        clock.now += 3600.0
        epoch = ledger.record_connection(ConnectionKind.RECONNECT)
        assert epoch.connected_at - epoch.gap_started_at == 3600.0

    def test_generation_within_retention_is_kept(self, ledger, clock):
        self.one_generation(ledger, clock, 3000.0)
        assert ledger.purge_done(older_than=2000.0) == 0
        assert ledger.reconnect_timestamps() == (3000.0,)

    def test_unfinished_generation_is_not_deleted(self, ledger, clock):
        clock.now = 1000.0
        ledger.record_connection(ConnectionKind.RECONNECT)
        clock.now = 9000.0
        assert ledger.purge_done(older_than=8000.0) == 0
        assert [e.generation for e in ledger.pending()] == [1]
