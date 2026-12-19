"""Plugin background jobs and event hooks.

Periodic loops and socket events attach through BotPlugin hooks. Jobs that use
the engine share the concurrency cap with requests and reviews.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from test_application import FakeSlackClient, write_profile

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.core.application import Application
from slack_cli_agent.core.slots import ThreadSlots
from slack_cli_agent.core.spawn import InlineTaskSpawner, TaskSpawner
from slack_cli_agent.plugin.base import BotPlugin
from slack_cli_agent.plugin.hooks import (
    BackgroundJob,
    EngineSlot,
    EventHandler,
    HookEvent,
    SlotUnavailable,
    background_runners,
    engine_slot,
    event_callbacks,
)
from slack_cli_agent.slack.gateway import SlackGateway


class _Plugin(BotPlugin):
    name = "sample"

    def __init__(
        self,
        jobs: Sequence[BackgroundJob] = (),
        handlers: Sequence[EventHandler] = (),
    ) -> None:
        self._jobs = tuple(jobs)
        self._handlers = tuple(handlers)

    def background_jobs(self) -> Sequence[BackgroundJob]:
        return self._jobs

    def event_handlers(self) -> Sequence[EventHandler]:
        return self._handlers


def test_default_plugin_has_no_job_and_no_hook() -> None:
    class Bare(BotPlugin):
        name = "bare"

    assert tuple(Bare().background_jobs()) == ()
    assert tuple(Bare().event_handlers()) == ()


class _Policy:
    """Owner U0 passes anywhere; others only in registered channel C1."""

    def principal_for(self, channel: str, user: str) -> Principal:
        trust = TrustLevel.OWNER if user == "U0" else TrustLevel.GENERAL
        return Principal(user, channel, trust, channel.startswith("D"))

    def accepts_request(self, principal: Principal) -> bool:
        return principal.trust is TrustLevel.OWNER or principal.channel == "C1"


class _CountingSpawner(TaskSpawner):
    def __init__(self) -> None:
        self.names: list[str] = []

    def spawn(self, name: str, work: Any) -> None:
        self.names.append(name)
        threading.Thread(target=self._guarded(name, work), daemon=True).start()


def _wire(
    hooks: Sequence[EventHandler],
    slots: ThreadSlots,
    spawn: TaskSpawner | None = None,
    wait_sec: float = 1,
    max_pending: int = 16,
) -> SlackGateway:
    gateway = SlackGateway(client=None)
    for event_type, callback in event_callbacks(
        [_Plugin(handlers=hooks)],
        spawn or InlineTaskSpawner(),
        slots,
        wait_sec,
        policy=_Policy(),
        self_user_id=lambda: "UBOT",
        max_pending=max_pending,
    ):
        gateway.on(event_type, callback)
    return gateway


def _wait_until(cond: Any, sec: float = 2) -> bool:
    deadline = time.time() + sec
    while not cond() and time.time() < deadline:
        time.sleep(0.02)
    return bool(cond())


def test_takes_and_returns_slot_only_in_engine_section() -> None:
    slots = ThreadSlots(1)
    engine = engine_slot(slots, wait_sec=0.1)
    with engine():
        assert slots.acquire(timeout=0) is None
    token = slots.acquire(timeout=0)
    assert token is not None


def test_waits_until_slot_frees_if_upper_bound_full() -> None:
    slots = ThreadSlots(1)
    held = slots.acquire(timeout=0)
    assert held is not None
    ran = threading.Event()

    def enter() -> None:
        with engine_slot(slots, wait_sec=5, poll_sec=0.05)():
            ran.set()

    worker = threading.Thread(target=enter)
    worker.start()
    time.sleep(0.2)
    assert not ran.is_set()
    slots.release(held)
    worker.join(2)
    assert ran.is_set()


def test_slot_unavailable_when_no_slot_opens_even_after_waiting() -> None:
    slots = ThreadSlots(1)
    assert slots.acquire(timeout=0) is not None
    with pytest.raises(SlotUnavailable), engine_slot(slots, wait_sec=0.05)():
        pytest.fail("자리 없이 실행됐다")


def test_a_verdict_only_job_does_not_take_a_slot() -> None:
    slots = ThreadSlots(1)
    assert slots.acquire(timeout=0) is not None
    calls: list[int] = []
    job = BackgroundJob(name="tick", run=lambda engine: calls.append(1), interval_sec=60)
    (runner,) = background_runners([_Plugin([job])], "worker", slots, wait_sec=0.05)
    runner.start()
    try:
        assert _wait_until(lambda: calls)
    finally:
        runner.stop()
        runner.join(1)


def test_skips_this_round_and_asks_again_next_round_when_no_slot() -> None:
    slots = ThreadSlots(1)
    held = slots.acquire(timeout=0)
    ticks: list[int] = []
    ran: list[int] = []

    def run(engine: EngineSlot) -> None:
        ticks.append(1)
        with engine():
            ran.append(1)

    job = BackgroundJob(name="t", run=run, interval_sec=0.05)
    (runner,) = background_runners([_Plugin([job])], "worker", slots, wait_sec=0.05)
    runner.start()
    try:
        assert _wait_until(lambda: len(ticks) >= 2)
        assert ran == []
        slots.release(held)
        assert _wait_until(lambda: ran)
    finally:
        runner.stop()
        runner.join(1)


@pytest.mark.slow
def test_stop_during_slot_standby_halts_immediately() -> None:
    slots = ThreadSlots(1)
    assert slots.acquire(timeout=0) is not None
    entered = threading.Event()
    ran: list[int] = []

    def run(engine: EngineSlot) -> None:
        entered.set()
        with engine():
            ran.append(1)

    job = BackgroundJob(name="t", run=run, interval_sec=60)
    (runner,) = background_runners([_Plugin([job])], "worker", slots, wait_sec=900)
    runner.start()
    assert entered.wait(2)
    started = time.time()
    runner.stop()
    runner.join(3)
    assert not runner.is_running()
    assert time.time() - started < 2.5
    assert ran == []


def test_a_registered_job_runs_periodically() -> None:
    calls: list[float] = []
    job = BackgroundJob(name="tick", run=lambda engine: calls.append(time.time()), interval_sec=0.05)
    (runner,) = background_runners([_Plugin([job])], "worker", ThreadSlots(2), wait_sec=1)
    assert runner.name == "sample:tick"
    runner.start()
    try:
        assert _wait_until(lambda: len(calls) >= 3)
    finally:
        runner.stop()
        runner.join(1)


def test_splits_jobs_by_process() -> None:
    plugin = _Plugin(
        [
            BackgroundJob(name="w", run=lambda engine: None, interval_sec=1),
            BackgroundJob(name="i", run=lambda engine: None, interval_sec=1, process="ingress"),
        ]
    )
    slots = ThreadSlots(1)
    assert [r.name for r in background_runners([plugin], "worker", slots, 1)] == ["sample:w"]
    assert [r.name for r in background_runners([plugin], "ingress", slots, 1)] == ["sample:i"]


def test_unknown_process_is_rejected() -> None:
    with pytest.raises(ValueError):
        BackgroundJob(name="x", run=lambda engine: None, interval_sec=1, process="both")


def test_event_hook_takes_slot_in_engine_section_and_gets_requester_grade() -> None:
    slots = ThreadSlots(1)
    seen: list[HookEvent] = []
    held_during: list[bool] = []

    def on_msg(call: HookEvent) -> None:
        seen.append(call)
        with call.engine():
            held_during.append(slots.acquire(timeout=0) is None)

    gateway = _wire([EventHandler(event_type="message", name="h", handle=on_msg)], slots)
    gateway.dispatch("message", {"channel": "C1", "user": "U1", "ts": "1.0"})
    assert [c.principal.trust for c in seen] == [TrustLevel.GENERAL]
    assert held_during == [True]
    assert slots.acquire(timeout=0) is not None


def test_filtered_event_uses_neither_thread_nor_slot() -> None:
    slots = ThreadSlots(1)
    spawn = _CountingSpawner()
    seen: list[HookEvent] = []
    hook = EventHandler(
        event_type="message",
        name="join",
        handle=seen.append,
        accepts=lambda e: e.get("subtype") == "channel_join",
    )
    gateway = _wire([hook], slots, spawn)
    for i in range(50):
        gateway.dispatch("message", {"channel": "C1", "user": "U1", "ts": f"{i}.0"})
    assert spawn.names == []
    assert slots.acquire(timeout=0) is not None


def test_bot_resend_disallowed_event_does_not_reach_hook() -> None:
    seen: list[HookEvent] = []
    gateway = _wire([EventHandler(event_type="message", name="h", handle=seen.append)], ThreadSlots(1))
    gateway.dispatch("message", {"channel": "C1", "user": "UBOT", "ts": "1.0"})
    gateway.dispatch("message", {"channel": "C1", "user": "U2", "bot_id": "B", "ts": "2.0"})
    gateway.dispatch("message", {"channel": "C9", "user": "U1", "ts": "3.0"})
    gateway.dispatch("message", {"channel": "D1", "user": "U1", "ts": "4.0"})
    gateway.dispatch("message", {"channel": "C1", "user": "U1", "ts": "5.0"})
    gateway.dispatch("message", {"channel": "C1", "user": "U1", "ts": "5.0"})
    assert [c.event["ts"] for c in seen] == ["5.0"]


def test_audience_all_passes_unregistered_channel_too_as_general() -> None:
    seen: list[HookEvent] = []
    hook = EventHandler(event_type="message", name="h", handle=seen.append, audience="all")
    gateway = _wire([hook], ThreadSlots(1))
    gateway.dispatch("message", {"channel": "C9", "user": "U1", "ts": "1.0"})
    assert [(c.principal.channel, c.principal.trust) for c in seen] == [("C9", TrustLevel.GENERAL)]


def test_event_that_did_not_get_slot_is_notified_as_failure() -> None:
    slots = ThreadSlots(1)
    assert slots.acquire(timeout=0) is not None
    dropped: list[HookEvent] = []

    def handle(call: HookEvent) -> None:
        with call.engine():
            pytest.fail("자리 없이 실행됐다")

    hook = EventHandler(event_type="message", name="h", handle=handle, on_unavailable=dropped.append)
    gateway = _wire([hook], slots, wait_sec=0.05)
    gateway.dispatch("message", {"channel": "C1", "user": "U1", "ts": "1.0"})
    assert [c.event["ts"] for c in dropped] == ["1.0"]


def test_events_piling_while_slots_full_stack_standby_only_to_upper_bound() -> None:
    slots = ThreadSlots(1)
    held = slots.acquire(timeout=0)
    spawn = _CountingSpawner()
    dropped: list[HookEvent] = []
    ran: list[str] = []

    def handle(call: HookEvent) -> None:
        with call.engine():
            ran.append(call.event["ts"])

    hook = EventHandler(event_type="message", name="h", handle=handle, on_unavailable=dropped.append)
    gateway = _wire([hook], slots, spawn, wait_sec=5, max_pending=3)
    for i in range(20):
        gateway.dispatch("message", {"channel": "C1", "user": "U1", "ts": f"{i}.0"})
    assert len(spawn.names) == 3
    assert len(dropped) == 17
    slots.release(held)
    assert _wait_until(lambda: len(ran) == 3)


def test_event_hook_exception_does_not_leak_to_gateway() -> None:
    def boom(call: HookEvent) -> None:
        raise RuntimeError("x")

    gateway = _wire([EventHandler(event_type="message", name="b", handle=boom)], ThreadSlots(1))
    gateway.dispatch("message", {"channel": "C1", "user": "U1", "ts": "1.0"})


def test_core_handler_runs_first_even_with_a_message_hook_attached(tmp_path: Path) -> None:
    hook = EventHandler(event_type="message", name="h", handle=lambda call: None)
    app = Application(write_profile(tmp_path), FakeSlackClient(), plugins=[_Plugin(handlers=[hook])])
    ingress = app.ingress()
    gateway = SlackGateway(client=None)
    ingress.register(gateway)
    handlers = gateway._handlers["message"]
    # Order: core handler, this plugin's hook, core join-welcome hook.
    assert len(handlers) == 3
    assert handlers[0] == ingress.handle_message


def test_application_puts_plugin_job_into_per_process_service(tmp_path: Path) -> None:
    plugin = _Plugin(
        [
            BackgroundJob(name="w", run=lambda engine: None, interval_sec=60),
            BackgroundJob(name="i", run=lambda engine: None, interval_sec=60, process="ingress"),
        ],
        [EventHandler(event_type="member_joined_channel", name="h", handle=lambda call: None)],
    )
    app = Application(write_profile(tmp_path), FakeSlackClient(), plugins=[plugin])
    worker_names = app.worker_services(app.worker()).runner_names
    ingress_names = app.ingress_services(lambda reason: None).runner_names
    assert "sample:w" in worker_names and "sample:i" not in worker_names
    assert "sample:i" in ingress_names and "sample:w" not in ingress_names
    gateway = SlackGateway(client=None)
    app.ingress().register(gateway)
    assert gateway.handler_count("member_joined_channel") == 1
