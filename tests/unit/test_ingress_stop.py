"""The agent stop button: only an allowed user's click marks the running turn of that thread."""

from __future__ import annotations

from pathlib import Path

from identity_support import fake_identity
from test_ingress import FakeWebClient, RecordingAdminCommand, make_channels, make_ingress, make_profile

from slack_cli_agent.admin.router import AdminRouter
from slack_cli_agent.auth.policy import AccessPolicy
from slack_cli_agent.config.channel import ChannelRegistry
from slack_cli_agent.core.access import RequestAccess
from slack_cli_agent.core.context import RequestContext
from slack_cli_agent.jobs.queue import SqliteJobQueue
from slack_cli_agent.observability.notices import NoticeCatalog
from slack_cli_agent.slack.gate import ResponseGate
from slack_cli_agent.slack.gateway import SlackGateway
from slack_cli_agent.slack.listener import EventListener


def stopped_event(thread_ts: str = "1.0", user: str = "U1", channel: str = "C1") -> dict:
    return {
        "type": "agent_session_stopped", "channel": channel, "thread_ts": thread_ts, "user": user,
        "event_ts": "9.9", "streaming_message_ts": [],
    }


def running(queue: SqliteJobQueue, ts: str = "1.0", user: str = "U1"):
    queue.enqueue(RequestContext(channel="C1", user=user, ts=ts, thread_ts=ts, text="q"))
    job = queue.claim_next("w")
    assert job is not None
    return job


def make(tmp_path, queue):
    listener = EventListener(
        FakeWebClient(), ChannelRegistry(Path("/nonexistent.json")), ResponseGate(), identity=fake_identity(),
    )
    return make_ingress(
        listener=listener, queue=queue, admin_router=AdminRouter([RecordingAdminCommand()]), tmp_path=tmp_path,
    )


def test_the_requester_marks_the_running_turn(tmp_path, database) -> None:
    queue = SqliteJobQueue(database)
    job = running(queue)

    make(tmp_path, queue).handle_agent_session_stopped(stopped_event())

    assert queue.stop_requested(job.id, job.lease) is True


def test_the_owner_marks_a_turn_somebody_else_started(tmp_path, database) -> None:
    queue = SqliteJobQueue(database)
    job = running(queue, user="U1")

    make(tmp_path, queue).handle_agent_session_stopped(stopped_event(user="U_OWNER"))

    assert queue.stop_requested(job.id, job.lease) is True


def test_a_third_party_is_ignored(tmp_path, database) -> None:
    queue = SqliteJobQueue(database)
    job = running(queue, user="U1")

    make(tmp_path, queue).handle_agent_session_stopped(stopped_event(user="U9"))

    assert queue.stop_requested(job.id, job.lease) is False


def test_the_same_event_twice_marks_once_and_enqueues_nothing(
    tmp_path, database,
) -> None:
    queue = SqliteJobQueue(database)
    job = running(queue)
    ingress = make(tmp_path, queue)

    ingress.handle_agent_session_stopped(stopped_event())
    ingress.handle_agent_session_stopped(stopped_event())

    assert queue.stop_requested(job.id, job.lease) is True
    assert queue.counts().get("QUEUED", 0) == 0


def test_a_queued_job_is_not_cancelled(tmp_path, database) -> None:
    queue = SqliteJobQueue(database)
    queue.enqueue(RequestContext(channel="C1", user="U1", ts="1.0", thread_ts="1.0", text="q"))

    make(tmp_path, queue).handle_agent_session_stopped(stopped_event())

    assert queue.counts().get("QUEUED") == 1
    job = queue.claim_next("w")
    assert job is not None
    assert queue.stop_requested(job.id, job.lease) is False


def test_an_event_without_a_thread_is_ignored(tmp_path, database) -> None:
    queue = SqliteJobQueue(database)
    job = running(queue)

    make(tmp_path, queue).handle_agent_session_stopped(stopped_event(thread_ts=""))

    assert queue.stop_requested(job.id, job.lease) is False


def test_the_event_is_registered_on_the_gateway(tmp_path, database) -> None:
    gateway = SlackGateway(client=FakeWebClient())
    make(tmp_path, SqliteJobQueue(database)).register(gateway)

    assert gateway.handler_count("agent_session_stopped") == 1


def test_a_controller_may_stop_another_users_turn(tmp_path) -> None:
    profile = make_profile(tmp_path)
    object.__setattr__(profile, "controller_user_ids", frozenset({"U_CTRL"}))
    channels = make_channels(tmp_path)
    access = RequestAccess(
        policy=AccessPolicy(profile, channels), channels=channels, channel_name=lambda c: c,
        notices=NoticeCatalog(), reply=lambda *_: None, owner_user_id="U_OWNER",
    )

    assert access.may_stop("C1", "U_CTRL", "U1") is True
    assert access.may_stop("C1", "U1", "U1") is True
    assert access.may_stop("C1", "U9", "U1") is False
    assert access.may_stop("C1", "", "") is False
