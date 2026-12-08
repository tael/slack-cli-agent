"""Watch queue preserves the context captured at enqueue time."""

from __future__ import annotations

import json

import pytest

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.reliability.watchjobs import WatchJobQueue
from slack_cli_agent.storage.database import Database


class clocked_queue(WatchJobQueue):
    """Subclass, not an instance attribute: the real queue has no clock dict to override."""

    def __init__(self, database: Database) -> None:
        self.clock_time = {"값": 1000.0}
        super().__init__(database, now=lambda: self.clock_time["값"])


@pytest.fixture
def queue(database: Database) -> clocked_queue:
    return clocked_queue(database)


class TestRegistrationContextPreserved:
    def test_marker_target_message_comes_back(self, queue) -> None:
        """Removing the watch reaction on completion needs the message ts."""
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2")
        job = queue.due(now=2000.0, min_gap=0.0)[0]
        assert job.msg_ts == "222.2"

    def test_permission_context_comes_back(self, queue) -> None:
        """The trust the follow-up prompt runs under is fixed at enqueue time."""
        queue.enqueue("C1", "111.1", "배포 확인", trust=TrustLevel.OWNER)
        job = queue.due(now=2000.0, min_gap=0.0)[0]
        assert job.trust is TrustLevel.OWNER

    def test_default_permission_is_general(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        job = queue.due(now=2000.0, min_gap=0.0)[0]
        assert job.trust is TrustLevel.GENERAL
        assert job.msg_ts == ""

    def test_plugin_value_round_trips(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", extra={"org_admin": True})
        job = queue.due(now=2000.0, min_gap=0.0)[0]
        assert job.extra == {"org_admin": True}

    def test_lookup_survives_even_if_extra_is_broken(self, database, queue) -> None:
        """Hand-edited or legacy rows can hold a value that is not JSON."""
        queue.enqueue("C1", "111.1", "배포 확인")
        database.connect().execute("UPDATE watch_jobs SET extra = '{망가짐'")
        job = queue.due(now=2000.0, min_gap=0.0)[0]
        assert job.extra == {}

    def test_the_expiry_lookup_also_gives_the_same_context(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", msg_ts="222.2", trust=TrustLevel.TRUSTED)
        job = queue.expired(now=99999.0, max_age=10.0)[0]
        assert (job.msg_ts, job.trust) == ("222.2", TrustLevel.TRUSTED)


class TestCheckCount:
    def test_right_after_registration_it_is_0(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인")
        assert queue.due(now=2000.0, min_gap=0.0)[0].checks == 0

    def test_increases_each_time_it_confirms(self, queue) -> None:
        """A check cap is only enforceable if the count survives in the row."""
        job_id = queue.enqueue("C1", "111.1", "배포 확인")
        queue.mark_checked(job_id, at=1100.0)
        queue.mark_checked(job_id, at=1200.0)
        assert queue.due(now=2000.0, min_gap=0.0)[0].checks == 2

    def test_over_upper_bound_drops_out_of_confirmation_targets(self, queue) -> None:
        """Stops a job that never finishes from calling the engine forever."""
        job_id = queue.enqueue("C1", "111.1", "배포 확인")
        for round_number in range(3):
            queue.mark_checked(job_id, at=1100.0 + round_number)
        assert queue.due(now=2000.0, min_gap=0.0, max_checks=3) == []
        assert len(queue.due(now=2000.0, min_gap=0.0, max_checks=4)) == 1

    def test_no_restriction_if_upper_bound_not_given(self, queue) -> None:
        job_id = queue.enqueue("C1", "111.1", "배포 확인")
        for round_number in range(50):
            queue.mark_checked(job_id, at=1100.0 + round_number)
        assert len(queue.due(now=2000.0, min_gap=0.0)) == 1

    def test_over_upper_bound_item_appears_in_expiry_lookup(self, queue) -> None:
        """Dropped from due(), it would be abandoned if expired() did not surface it."""
        job_id = queue.enqueue("C1", "111.1", "배포 확인")
        for round_number in range(3):
            queue.mark_checked(job_id, at=1100.0 + round_number)
        giving_up = queue.expired(now=1200.0, max_age=99999.0, max_checks=3)
        assert [job.id for job in giving_up] == [job_id]

    def test_done_item_does_not_appear_in_expiry_even_past_upper_bound(self, queue) -> None:
        job_id = queue.enqueue("C1", "111.1", "배포 확인")
        for round_number in range(3):
            queue.mark_checked(job_id, at=1100.0 + round_number)
        queue.mark_done(job_id)
        assert queue.expired(now=1200.0, max_age=99999.0, max_checks=3) == []


class TestSerialization:
    def test_extra_stored_as_json(self, database, queue) -> None:
        """Plugins read this column from outside the queue, so the format is fixed."""
        queue.enqueue("C1", "111.1", "배포 확인", extra={"팀": "인프라"})
        value = database.connect().execute("SELECT extra FROM watch_jobs").fetchone()["extra"]
        assert json.loads(value) == {"팀": "인프라"}

    def test_empty_string_without_extra(self, database, queue) -> None:
        """Writing '{}' for an empty dict would be indistinguishable from never set."""
        queue.enqueue("C1", "111.1", "배포 확인")
        value = database.connect().execute("SELECT extra FROM watch_jobs").fetchone()["extra"]
        assert value == ""


class TestRunnerSlotPreserved:
    """The check turn runs much later in another process; if the channel workdir changed
    meanwhile, a recomputed path has no result file. Keep the absolute path from enqueue.
    """

    def test_the_registered_slot_is_given_back(self, queue) -> None:
        queue.enqueue("C1", "111.1", "배포 확인", workdir="/Users/Shared/bot-work")
        job = queue.due(now=2000.0, min_gap=0.0)[0]
        assert job.workdir == "/Users/Shared/bot-work"

    def test_omitted_is_empty(self, queue) -> None:
        """Legacy rows lack this value; empty means the caller falls back to its default."""
        queue.enqueue("C1", "111.1", "배포 확인")
        job = queue.due(now=2000.0, min_gap=0.0)[0]
        assert job.workdir == ""

    def test_result_file_name_comes_back(self, queue) -> None:
        """Watches sharing one result file would interleave output and complete wrongly."""
        queue.enqueue("C1", "111.1", "배포 확인", run_id="9f3a2b")
        job = queue.due(now=2000.0, min_gap=0.0)[0]
        assert job.run_id == "9f3a2b"

    def test_name_received_is_preserved_per_job_separately(self, queue) -> None:
        queue.enqueue("C1", "111.1", "첫째", run_id="aaa")
        queue.enqueue("C1", "222.2", "둘째", run_id="bbb")
        names = {j.run_id for j in queue.due(now=2000.0, min_gap=0.0)}
        assert names == {"aaa", "bbb"}
