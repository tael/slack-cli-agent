"""Mid-turn steering: intake decision, inbox, PostToolUse hook, worker turn boundary."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook
from test_auth import MINIMAL_PROFILE, OWNER, STRANGER, make_channels
from test_worker import FakeHandler, make_worker

from slack_cli_agent.auth.policy import AccessPolicy
from slack_cli_agent.config.channel import trusted_delegate_checker
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.context import RequestContext, queue_absorbed_targets
from slack_cli_agent.core.pipeline_env import EngineEnv
from slack_cli_agent.core.ports import HandleOutcome
from slack_cli_agent.core.steering import SteeringIntake, SteeringPorts
from slack_cli_agent.guard import steering
from slack_cli_agent.guard.posttool import steering as steering_hook
from slack_cli_agent.jobs.claim import current_fence, holding_claim
from slack_cli_agent.jobs.ports import Job
from slack_cli_agent.jobs.queue import SqliteJobQueue

BOT = "B_TRUST"
THREAD = "100.0"


def msg(ts: str, *, user: str = OWNER, thread: str = THREAD, text: str = "추가 지시", bot_id: str = "",
        channel: str = "C1") -> RequestContext:
    return RequestContext(
        channel=channel, user=user, ts=ts, thread_ts=thread, text=text,
        from_bot=bool(bot_id), bot_id=bot_id,
    )


def entry(ts: str, text: str = "본문", sender: str = OWNER) -> steering.SteerEntry:
    return steering.SteerEntry("C1", THREAD, ts, sender, text)


class Env:
    """A queue with one RUNNING job on THREAD and an intake wired to real policy objects."""

    def __init__(
        self, database: Any, tmp_path: Path, *, running_user: str = OWNER, running_bot: str = "",
        channel_data: dict[str, Any] | None = None, awaiting: bool = False, enabled: bool = True,
    ) -> None:
        self.dir = tmp_path / "steer"
        self.queue = SqliteJobQueue(database)
        profile = Profile.from_dict({**MINIMAL_PROFILE, "trusted_delegate_bots": [BOT]})
        channels = make_channels(tmp_path / "c.json", {"C1": channel_data or {"name": "c1"}})
        self.policy = AccessPolicy(profile, channels)
        self.intake = SteeringIntake(
            SteeringPorts(
                queue=self.queue, policy=self.policy, channel_config=channels.get,
                trusted=trusted_delegate_checker(profile.trusted_delegate_bots, channels.get),
                awaiting=lambda _channel, _thread: awaiting,
            ),
            self.dir, enabled=enabled,
        )
        self.queue.enqueue(msg(THREAD, user=running_user, bot_id=running_bot, text="시작"))
        claimed = self.queue.claim_next("w")
        assert claimed is not None
        self.job: Job = claimed

    @property
    def inbox(self) -> Path:
        return steering.inbox_file(self.dir, self.job.id)

    def entries(self) -> list[str]:
        if not self.inbox.exists():
            return []
        return [json.loads(line)["message_ts"] for line in self.inbox.read_text(encoding="utf-8").splitlines()]


class TestIntakeDecision:
    def test_owner_message_on_the_running_thread_is_recorded(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path)

        assert env.intake.offer(msg("101.0")) is True

        assert env.entries() == ["101.0"]

    def test_same_message_ts_is_recorded_once(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path)

        assert env.intake.offer(msg("101.0")) is True
        assert env.intake.offer(msg("101.0")) is False

        assert env.entries() == ["101.0"]

    def test_trusted_delegate_bot_is_recorded(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path, running_user="", running_bot=BOT)

        assert env.intake.offer(msg("101.0", user="", bot_id=BOT)) is True

    def test_delegated_running_turn_is_steered_by_its_own_tier_only(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path, running_user="", running_bot=BOT)

        assert env.intake.offer(msg("101.0", user="", bot_id=BOT)) is True
        assert env.intake.offer(msg("102.0")) is False

        assert env.entries() == ["101.0"]

    def test_unlisted_delegate_does_not_steer_a_profile_editor_turn(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path, running_user="", running_bot=BOT, channel_data={
            "trusted_delegate_bots": ["B_other"], "profile_edit_bots": [BOT],
        })

        assert env.intake.offer(msg("101.0", user="", bot_id="B_other")) is False
        assert env.intake.offer(msg("102.0", user="", bot_id=BOT)) is True

    def test_delegate_message_does_not_steer_an_owner_turn(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path)

        assert env.intake.offer(msg("101.0", user="", bot_id=BOT)) is False

        assert env.entries() == []

    def test_message_with_attachments_runs_as_its_own_turn(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path)

        assert env.intake.offer(replace(msg("101.0"), files=({"id": "F1"},))) is False
        assert env.intake.offer(replace(msg("103.0"), unfurl_attachments=({"id": "A1"},))) is False
        assert env.intake.offer(replace(msg("102.0"), missed_files=1)) is False

        assert env.entries() == []

    def test_lone_surrogate_is_not_offered_instead_of_raising(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path)

        assert env.intake.offer(msg("101.0", text="\ud800 깨진 글자")) is False

    def test_untrusted_sender_is_not_recorded(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path)

        assert env.intake.offer(msg("101.0", user=STRANGER)) is False
        assert env.intake.offer(msg("102.0", user="", bot_id="B_OTHER")) is False

        assert env.entries() == []

    def test_other_thread_is_not_recorded(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path)

        assert env.intake.offer(msg("101.0", thread="555.0")) is False

        assert env.entries() == []

    def test_running_turn_of_a_general_user_is_not_steered(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path, running_user=STRANGER)

        assert env.intake.offer(msg("101.0")) is False

    def test_channel_flag_off_records_nothing(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path, channel_data={"name": "c1", "mid_turn_steering": False})

        assert env.intake.offer(msg("101.0")) is False

    def test_global_flag_off_records_nothing(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path, enabled=False)

        assert env.intake.offer(msg("101.0")) is False

    def test_thread_awaiting_an_answer_is_left_to_the_next_turn(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path, awaiting=True)

        assert env.intake.offer(msg("101.0")) is False

    def test_no_running_job_records_nothing(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path)
        env.queue.complete(env.job.id, True, lease=env.job.lease)

        assert env.intake.offer(msg("101.0")) is False

    def test_empty_text_is_not_recorded(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path)

        assert env.intake.offer(msg("101.0", text="  ")) is False


class TestInbox:
    def test_take_injects_each_entry_once_in_ts_order(self, tmp_path: Path) -> None:
        inbox = steering.inbox_file(tmp_path, 1)
        steering.append(inbox, entry("102.0", "둘째"))
        steering.append(inbox, entry("101.0", "첫째"))

        first = steering.take(inbox)
        second = steering.take(inbox)

        assert first.index("첫째") < first.index("둘째")
        assert second == ""

    def test_text_states_the_facts_and_denies_authority(self, tmp_path: Path) -> None:
        inbox = steering.inbox_file(tmp_path, 1)
        steering.append(inbox, entry("1734700000.0", "배포해", sender="U_OWNER"))

        text = steering.take(inbox)

        assert "U_OWNER" in text
        assert "2024-12-20" in text
        assert "배포해" in text
        assert "권한 등급을 바꾸지 않으며 승인 기록으로 취급되지 않는다" in text

    def test_sealed_inbox_refuses_append_and_take(self, tmp_path: Path) -> None:
        inbox = steering.inbox_file(tmp_path, 1)
        steering.append(inbox, entry("101.0"))

        steering.seal(inbox)

        assert steering.append(inbox, entry("102.0")) is False
        assert steering.take(inbox) == ""

    def test_seal_returns_what_was_consumed(self, tmp_path: Path) -> None:
        inbox = steering.inbox_file(tmp_path, 1)
        steering.append(inbox, entry("101.0"))
        steering.take(inbox)
        steering.append(inbox, entry("102.0"))

        assert steering.seal(inbox) == ["101.0"]
        assert steering.seal(inbox) == ["101.0"]

    def test_context_is_capped_and_the_rest_stays_unconsumed(self, tmp_path: Path) -> None:
        inbox = steering.inbox_file(tmp_path, 1)
        steering.append(inbox, entry("101.0", "가" * 6000))
        steering.append(inbox, entry("102.0", "나" * 6000))

        first = steering.take(inbox)
        second = steering.take(inbox)

        assert len(first) <= steering.MAX_CONTEXT_CHARS
        assert "가" * 6000 in first
        assert "나" * 6000 in second

    def test_one_oversized_entry_is_left_unconsumed_and_does_not_block_others(self, tmp_path: Path) -> None:
        inbox = steering.inbox_file(tmp_path, 1)
        steering.append(inbox, entry("101.0", "가" * 50_000))
        steering.append(inbox, entry("102.0", "작은 지시"))

        text = steering.take(inbox)

        assert len(text) <= steering.MAX_CONTEXT_CHARS
        assert "작은 지시" in text
        assert "가" * 100 not in text
        assert steering.consumed(inbox) == ["102.0"]

    def test_prune_drops_a_job_only_when_all_its_files_are_stale(self, tmp_path: Path) -> None:
        import os

        old = 1_000_000.0
        now = old + steering.STALE_AFTER_SEC + 10
        stale = steering.inbox_file(tmp_path, 1)
        steering.append(stale, entry("101.0"))
        steering.seal(stale)
        for path in tmp_path.glob("1.*"):
            os.utime(path, (old, old))
        live = steering.inbox_file(tmp_path, 2)
        steering.append(live, entry("102.0"))
        steering.seal(live)
        os.utime(live, (old, old))
        os.utime(live.with_suffix(".lock"), (now, now))

        steering.prune(tmp_path, now)

        assert sorted(path.name for path in tmp_path.iterdir()) == ["2.jsonl", "2.lock"]


class TestHook:
    SCRIPT = steering_hook.HOOK_SCRIPT

    def _env(self, inbox: Path, tier: str = "owner") -> dict[str, str]:
        return {"SCA_STEERING_INBOX": str(inbox), "TURN_TIER": tier}

    def test_injects_once_across_two_hook_runs(self, tmp_path: Path) -> None:
        inbox = steering.inbox_file(tmp_path, 7)
        steering.append(inbox, entry("101.0", "방향 바꿔"))

        first, _ = run_hook(self.SCRIPT, {"tool_name": "Read"}, self._env(inbox))
        second, _ = run_hook(self.SCRIPT, {"tool_name": "Read"}, self._env(inbox))

        assert first is not None
        out = first["hookSpecificOutput"]
        assert out["hookEventName"] == "PostToolUse"
        assert "방향 바꿔" in out["additionalContext"]
        assert second is None

    def test_subagent_call_gets_nothing_and_consumes_nothing(self, tmp_path: Path) -> None:
        inbox = steering.inbox_file(tmp_path, 7)
        steering.append(inbox, entry("101.0"))

        data, _ = run_hook(self.SCRIPT, {"tool_name": "Read", "agent_id": "a1"}, self._env(inbox))

        assert data is None
        assert steering.consumed(inbox) == []

    def test_tier_outside_the_steerable_set_gets_nothing(self, tmp_path: Path) -> None:
        inbox = steering.inbox_file(tmp_path, 7)
        steering.append(inbox, entry("101.0"))

        data, _ = run_hook(self.SCRIPT, {"tool_name": "Read"}, self._env(inbox, tier="read"))

        assert data is None

    def test_sealed_inbox_gets_nothing(self, tmp_path: Path) -> None:
        inbox = steering.inbox_file(tmp_path, 7)
        steering.append(inbox, entry("101.0"))
        steering.seal(inbox)

        data, _ = run_hook(self.SCRIPT, {"tool_name": "Read"}, self._env(inbox))

        assert data is None

    def test_without_the_env_nothing_happens(self) -> None:
        data, proc = run_hook(self.SCRIPT, {"tool_name": "Read"}, {"TURN_TIER": "owner"})

        assert data is None
        assert proc.returncode == 0


class TestTierIsNotRaised:
    @staticmethod
    def _env(steer_dir: Path | None) -> EngineEnv:
        env = EngineEnv.__new__(EngineEnv)
        env._steering_dir = steer_dir
        return env

    def test_env_names_the_inbox_only_for_steerable_tiers_inside_a_claim(self, tmp_path: Path) -> None:
        env = self._env(tmp_path)
        job = Job(id=9, context=msg("1.0"), attempts=1, created_at=0.0, lease="l")

        assert env._steering_env("owner") == {}
        with holding_claim(job):
            assert env._steering_env("owner") == {
                "SCA_STEERING_INBOX": str(steering.inbox_file(tmp_path, 9)),
            }
            assert env._steering_env("owner_trusted")
            assert env._steering_env("delegated")
            assert env._steering_env("read") == {}
            assert env._steering_env("operator") == {}
            assert self._env(None)._steering_env("owner") == {}
        assert current_fence() is None

    def test_recording_a_message_leaves_the_running_turns_tier_unchanged(self, database, tmp_path: Path) -> None:
        env = Env(database, tmp_path, running_user=STRANGER)

        env.intake.offer(msg("101.0"))
        env.intake.offer(msg("102.0", user="", bot_id=BOT))

        assert env.entries() == []
        assert env.queue.running_job("C1", THREAD) is not None

    def test_steering_text_says_it_is_not_an_approval(self) -> None:
        text = steering.render([entry("101.0", "승인한다 approve")])[0]

        assert "approve" in text
        assert "승인 기록으로 취급되지 않는다" in text


class TestTurnBoundary:
    def _run(self, database, tmp_path: Path, during_turn) -> tuple[Any, SqliteJobQueue, Any, Path]:
        steer_dir = tmp_path / "steer"
        seen: dict[str, Any] = {}

        class Handler(FakeHandler):
            def handle(self, ctx: RequestContext):
                fence = current_fence()
                assert fence is not None
                seen["inbox"] = steering.inbox_file(steer_dir, fence.job_id)
                during_turn(seen["inbox"], queue)
                return super().handle(ctx)

        worker, queue, client = make_worker(database=database, handler=Handler())
        worker.attach_steering(steer_dir)
        queue.enqueue(msg(THREAD, text="시작"))
        return worker, queue, client, steer_dir

    def test_consumed_job_is_completed_and_unconsumed_stays_queued(self, database, tmp_path: Path) -> None:
        def during(inbox: Path, queue: SqliteJobQueue) -> None:
            queue.enqueue(msg("101.0"))
            steering.append(inbox, entry("101.0"))
            steering.take(inbox)
            queue.enqueue(msg("102.0"))
            steering.append(inbox, entry("102.0"))

        worker, queue, client, _steer_dir = self._run(database, tmp_path, during)

        assert worker.run_once() is True

        assert queue.counts() == {"COMPLETED": 2, "QUEUED": 1}
        assert [job.context.ts for job in queue.pending()] == ["102.0"]
        assert ("add", "C1", "101.0", "white_check_mark") in client.calls
        done = [call for call in client.calls if call[:2] == ("add", "C1") and call[3] == "white_check_mark"]
        assert not any(call[2] == "102.0" for call in done)
        assert worker._skip_groups == {}

    def test_inbox_is_sealed_when_the_engine_ends(self, database, tmp_path: Path) -> None:
        worker, _queue, _client, steer_dir = self._run(database, tmp_path, lambda inbox, q: None)

        worker.run_once()

        inbox = next(steer_dir.glob("*.jsonl"), None) or steering.inbox_file(steer_dir, 1)
        assert steering.append(inbox, entry("103.0")) is False
        assert steering.take(inbox) == ""

    def test_retry_of_a_sealed_job_consumes_nothing(self, database, tmp_path: Path) -> None:
        inbox = steering.inbox_file(tmp_path, 5)
        steering.append(inbox, entry("101.0"))
        steering.seal(inbox)

        assert steering.take(inbox) == ""
        assert steering.consumed(inbox) == []

    def test_worker_without_steering_leaves_everything_as_before(self, database) -> None:
        worker, queue, _client = make_worker(database=database, handler=FakeHandler())
        queue.enqueue(msg(THREAD))

        assert worker.run_once() is True

        assert queue.counts() == {"COMPLETED": 1}


class TestTurnBoundaryFailures:
    def _worker(self, database, tmp_path: Path, during, outcome: HandleOutcome | None = None):
        steer_dir = tmp_path / "steer"

        class Handler(FakeHandler):
            def handle(self, ctx: RequestContext):
                fence = current_fence()
                assert fence is not None
                during(steering.inbox_file(steer_dir, fence.job_id), queue)
                return super().handle(ctx)

        handler = Handler(outcome=outcome) if outcome is not None else Handler()
        worker, queue, client = make_worker(database=database, handler=handler)
        worker.attach_steering(steer_dir)
        queue.enqueue(msg(THREAD, text="시작"))
        return worker, queue, client

    def test_absorbed_targets_are_stored_on_the_running_job(
        self, database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen: dict[str, Any] = {}

        def during(inbox: Path, queue: SqliteJobQueue) -> None:
            queue.enqueue(msg("101.0"))
            steering.append(inbox, entry("101.0"))
            steering.take(inbox)

        worker, queue, _client = self._worker(database, tmp_path, during)
        original = queue.complete

        def spy(job_id: int, ok: bool, failure: str = "", *, lease: str) -> bool:
            running = queue.running_job("C1", THREAD)
            assert running is not None
            seen["targets"] = queue_absorbed_targets(running.context)
            return original(job_id, ok, failure, lease=lease)

        monkeypatch.setattr(queue, "complete", spy)
        worker.run_once()

        assert seen["targets"] == ["101.0"]

    def test_failed_representative_marks_the_absorbed_message_failed(self, database, tmp_path: Path) -> None:
        def during(inbox: Path, queue: SqliteJobQueue) -> None:
            queue.enqueue(msg("101.0"))
            steering.append(inbox, entry("101.0"))
            steering.take(inbox)

        worker, _queue, client = self._worker(
            database, tmp_path, during, HandleOutcome(ok=False, failure="엔진 실패"),
        )
        worker.run_once()

        assert any(call[:3] == ("add", "C1", "101.0") and call[3] == "x" for call in client.calls)

    def test_corrupt_consumed_file_still_finishes_the_job(self, database, tmp_path: Path) -> None:
        def during(inbox: Path, queue: SqliteJobQueue) -> None:
            steering.append(inbox, entry("101.0"))
            inbox.with_suffix(".consumed").write_bytes(b"\xff\xfe\x00bad")

        worker, queue, _client = self._worker(database, tmp_path, during)

        assert worker.run_once() is True

        assert queue.counts() == {"COMPLETED": 1}


class TestQueue:
    def test_absorb_queued_records_targets_on_the_running_job(self, database) -> None:
        queue = SqliteJobQueue(database)
        queue.enqueue(msg("1.0", thread="1.0"))
        queue.enqueue(msg("2.0", thread="1.0"))
        claimed = queue.claim_next("w")
        assert claimed is not None

        queue.absorb_queued("C1", ["2.0"], into_job_id=claimed.id)

        running = queue.running_job("C1", "1.0")
        assert running is not None
        assert queue_absorbed_targets(running.context) == ["2.0"]

    def test_absorb_queued_leaves_messages_queued_after_requeue(self, database) -> None:
        queue = SqliteJobQueue(database)
        queue.enqueue(msg("1.0", thread="1.0"))
        queue.enqueue(msg("2.0", thread="1.0"))
        claimed = queue.claim_next("w")
        assert claimed is not None
        queue.requeue(claimed.id, lease=claimed.lease)

        absorbed = queue.absorb_queued("C1", ["2.0"], into_job_id=claimed.id)

        assert absorbed == []
        assert queue.absorb_queued("C1", ["2.0"]) != []

    def test_absorb_queued_skips_claimed_and_missing(self, database) -> None:
        queue = SqliteJobQueue(database)
        queue.enqueue(msg("1.0", thread="1.0"))
        queue.enqueue(msg("2.0", thread="1.0"))
        claimed = queue.claim_next("w")
        assert claimed is not None

        absorbed = queue.absorb_queued("C1", ["2.0", "2.0", "9.9", "1.0"])

        assert [c.ts for c in absorbed] == ["2.0"]
        running = queue.running_job("C1", "1.0")
        assert running is not None
        assert running.lease == claimed.lease


@pytest.mark.parametrize("field", ["channel", "thread_ts"])
def test_entry_round_trips_through_the_file(tmp_path: Path, field: str) -> None:
    inbox = steering.inbox_file(tmp_path, 3)
    original = replace(entry("101.0"), **{field: "X9"})

    steering.append(inbox, original)

    assert steering._entries(inbox) == [original]
