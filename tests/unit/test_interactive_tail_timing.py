"""The interactive turn's tail after the last Stop: measured, split in the audit, and not overslept."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from pipeline_builders import build_pipeline, make_ctx, ok_response
from test_claude_interactive_transport import (
    Harness,
    ScriptedBackend,
    hook,
)

from slack_cli_agent.core.audit_execution_path import engine_tail_sec
from slack_cli_agent.engine.claude_interactive import transport as transport_mod
from slack_cli_agent.engine.claude_interactive.completion import (
    NS_PER_S,
    HookEvent,
    StopWaits,
    decide_completion,
    grace_remaining_s,
    last_stop_ns,
)
from slack_cli_agent.engine.claude_interactive.pty_driver import FakePtyBackend
from slack_cli_agent.engine.transcript import TimingEvent
from slack_cli_agent.observability.request_timing import (
    PART_KEYS,
    RequestTiming,
    attribute,
    with_engine_tail,
)
from slack_cli_agent.storage.stop_outcome import STOP_OUTCOME_ENV


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    (tmp_path / "cwd").mkdir()
    return Harness(tmp_path)


def _events(stop_ns: int, **stop_payload: object) -> list[HookEvent]:
    return [
        HookEvent("UserPromptSubmit", 1, {"prompt_id": "p1"}),
        HookEvent("Stop", stop_ns, {"prompt_id": "p1", **stop_payload}),
    ]


class TestGraceRemaining:
    def test_counts_down_from_the_last_stop(self) -> None:
        events = _events(10 * NS_PER_S)
        assert grace_remaining_s(events, now_ns=10 * NS_PER_S) == pytest.approx(2.0)
        assert grace_remaining_s(events, now_ns=11 * NS_PER_S) == pytest.approx(1.0)
        assert grace_remaining_s(events, now_ns=20 * NS_PER_S) == 0.0

    def test_no_timer_without_a_stop_or_for_a_continuation(self) -> None:
        assert grace_remaining_s(_events(5)[:1], now_ns=9) is None
        assert grace_remaining_s(_events(5, stop_hook_active=True), now_ns=9) is None

    def test_last_stop_stamp(self) -> None:
        assert last_stop_ns(_events(5)[:1]) is None
        assert last_stop_ns(_events(5)) == 5


def tail_of(result: dict[str, Any]) -> dict[str, float]:
    return cast("dict[str, float]", result["interactive"]["tail_sec"])


class TestTransportTail:
    def _run(self, harness: Harness, stop_at: float) -> tuple[dict[str, Any], float]:
        def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
            if now >= 1 and not list(turn_dir.glob("UserPromptSubmit-*")):
                hook(turn_dir, "UserPromptSubmit", 1)
            if now >= stop_at and not list(turn_dir.glob("Stop-*")):
                hook(turn_dir, "Stop", stop_at, last_assistant_message="답", stop_hook_active=False)

        harness.on_read = on_read
        done = harness.run()
        return json.loads(done.stdout), harness.clock.now()

    def test_completion_lands_on_the_grace_expiry_not_the_next_tick(self, harness: Harness) -> None:
        # A Stop at 8.2 expires its 2.0 s grace at 10.2; a fixed 0.5 s tick from
        # 8.25 would have decided at 10.25 or later.
        result, _ = self._run(harness, 8.2)
        tail = tail_of(result)
        assert tail["completion_wait_sec"] == pytest.approx(2.0, abs=0.02)

    def test_exit_and_terminate_are_reported(self, harness: Harness) -> None:
        result, _ = self._run(harness, 8.0)
        tail = tail_of(result)
        assert set(tail) == {"completion_wait_sec", "exit_wait_sec", "terminate_sec"}
        assert all(value >= 0 for value in tail.values())
        backend: ScriptedBackend = harness.backends[0]
        assert backend.exit_sent and backend.terminated

    def test_read_timeout_is_capped_by_the_poll_tick(self, harness: Harness) -> None:
        transport = harness.transport()
        assert transport._read_timeout([]) == transport_mod.POLL_S
        far = _events(int(harness.clock.now() * NS_PER_S))
        assert transport._read_timeout(far) == transport_mod.VERDICT_POLL_S
        past = _events(int((harness.clock.now() - 100) * NS_PER_S))
        assert transport._read_timeout(past) == transport_mod.MIN_GRACE_READ_S


class TestEngineTailField:
    def test_reads_the_block_of_a_parsed_result(self) -> None:
        raw = {"interactive": {"tail_sec": {"completion_wait_sec": 2.0, "exit_wait_sec": 1.5, "terminate_sec": 0}}}
        assert engine_tail_sec(raw) == {"completion_wait_sec": 2.0, "exit_wait_sec": 1.5}

    def test_reads_the_block_of_a_failed_run_stdout(self) -> None:
        stdout = json.dumps({"interactive": {"tail_sec": {"terminate_sec": 0.4}}})
        assert engine_tail_sec({"stdout": stdout}) == {"terminate_sec": 0.4}

    @pytest.mark.parametrize(
        "raw",
        [
            {},
            {"interactive": {}},
            {"interactive": {"tail_sec": "x"}},
            {"interactive": {"tail_sec": {"exit_wait_sec": True}}},
        ],
    )
    def test_ignores_missing_or_malformed(self, raw: dict[str, object]) -> None:
        assert engine_tail_sec(raw) == {}


def _ev(ts: float, kind: str) -> TimingEvent:
    return TimingEvent(ts=ts, kind=kind)


class TestBuckets:
    @staticmethod
    def _timing(engine_end: float) -> RequestTiming:
        events = [_ev(10, "api_request"), _ev(20, "assistant")]
        return attribute(events, start=0, engine_start=5, engine_end=engine_end)

    def test_tail_is_split_out_of_other(self) -> None:
        timing = with_engine_tail(
            self._timing(25.0),
            {"completion_wait_sec": 2.0, "exit_wait_sec": 1.5, "terminate_sec": 0.5},
        )
        assert timing.completion_wait_sec == pytest.approx(2.0)
        assert timing.exit_wait_sec == pytest.approx(1.5)
        assert timing.terminate_sec == pytest.approx(0.5)
        assert timing.other_sec == pytest.approx(1.0)
        assert timing.parts_sum == pytest.approx(25.0)

    def test_tail_never_exceeds_the_span_after_the_last_line(self) -> None:
        timing = with_engine_tail(self._timing(22.0), {"completion_wait_sec": 2.0, "exit_wait_sec": 9.0})
        assert timing.completion_wait_sec == pytest.approx(2.0)
        assert timing.exit_wait_sec == pytest.approx(0.0)
        assert timing.other_sec == 0
        assert timing.parts_sum == pytest.approx(22.0)

    def test_without_a_tail_other_keeps_everything(self) -> None:
        timing = with_engine_tail(self._timing(24.0), {})
        assert timing.other_sec == pytest.approx(4.0)
        assert timing.exit_wait_sec == 0

    def test_audit_dict_names_the_new_items(self) -> None:
        record = attribute([], start=0, engine_start=0, engine_end=1).as_audit_dict()
        for key in ("completion_wait_sec", "exit_wait_sec", "terminate_sec"):
            assert key in PART_KEYS and key in record


class _StubCalculator:
    """Puts 4.2 s of the request into other_sec, as the engine tail did."""

    def compute(self, **_: Any) -> RequestTiming:
        return RequestTiming(elapsed_sec=10.0, model_api_sec=5.8, other_sec=4.2, transcript=True)


def test_pipeline_audit_row_splits_the_tail_out_of_other() -> None:
    raw = {
        "interactive": {
            "execution_path": "interactive",
            "tail_sec": {
                "completion_wait_sec": 2.0,
                "exit_wait_sec": 1.2,
                "terminate_sec": 0.3,
            },
        }
    }
    response = replace(ok_response(), raw=raw)
    pipeline, deps = build_pipeline(responses=[response], request_timing=_StubCalculator())
    pipeline.handle(make_ctx(channel="D1", user="U1"))
    breakdown = deps["audit"].records[-1]["time_breakdown"]
    assert breakdown["completion_wait_sec"] == 2.0
    assert breakdown["exit_wait_sec"] == 1.2
    assert breakdown["terminate_sec"] == 0.3
    assert breakdown["other_sec"] == pytest.approx(0.7)


def _verdict(at: int, outcome: str, **payload: object) -> HookEvent:
    body = {"prompt_id": "p1", "outcome": outcome, "stop_hook_active": False, **payload}
    return HookEvent("StopOutcome", at, body)


class TestStopVerdict:
    def test_allow_completes_before_the_grace(self) -> None:
        events = [
            *_events(10 * NS_PER_S, last_assistant_message="답"),
            _verdict(11, "allow", last_assistant_message="답"),
        ]
        done = decide_completion(events, now_ns=10 * NS_PER_S + 1)
        assert done is not None and done.reason == "stop"
        assert grace_remaining_s(events, now_ns=10 * NS_PER_S) == 0.0

    def test_block_keeps_waiting_for_the_continuation(self) -> None:
        events = [*_events(10 * NS_PER_S), _verdict(11, "block")]
        assert decide_completion(events, now_ns=10 * NS_PER_S + 1) is None

    def test_no_verdict_falls_back_to_the_grace(self) -> None:
        events = _events(10 * NS_PER_S)
        assert decide_completion(events, now_ns=11 * NS_PER_S) is None
        assert decide_completion(events, now_ns=12 * NS_PER_S) is not None

    def test_deferred_hook_is_not_an_allow(self) -> None:
        events = [*_events(10 * NS_PER_S), _verdict(11, "defer")]
        assert decide_completion(events, now_ns=10 * NS_PER_S + 1) is None

    def test_verdicts_must_pair_with_stops(self) -> None:
        # Two Stops (the first was blocked) but only the first verdict is recorded.
        events = [
            HookEvent("UserPromptSubmit", 1, {"prompt_id": "p1"}),
            HookEvent("Stop", 5 * NS_PER_S, {"prompt_id": "p1"}),
            _verdict(6, "block"),
            HookEvent("Stop", 9 * NS_PER_S, {"prompt_id": "p1", "stop_hook_active": True}),
        ]
        done = decide_completion(events, now_ns=9 * NS_PER_S + 1)
        assert done is not None  # a continuation completes at once on its own rule
        stale = [events[0], events[1], _verdict(6, "allow"), HookEvent("Stop", 9 * NS_PER_S, {"prompt_id": "p1"})]
        assert decide_completion(stale, now_ns=9 * NS_PER_S + 1) is None

    def test_verdict_for_other_answer_does_not_count(self) -> None:
        events = [
            *_events(10 * NS_PER_S, last_assistant_message="새 답"),
            _verdict(11, "allow", last_assistant_message="옛 답"),
        ]
        assert decide_completion(events, now_ns=10 * NS_PER_S + 1) is None

    def test_teammate_turn_ignores_the_verdict(self) -> None:
        events = [
            HookEvent("UserPromptSubmit", 1, {"prompt_id": "p1"}),
            HookEvent("PreToolUse", 2, {"prompt_id": "p1", "tool_name": "Agent", "tool_input": {"name": "a"}}),
            HookEvent("Stop", 10 * NS_PER_S, {"prompt_id": "p1"}),
            _verdict(11, "allow"),
        ]
        assert decide_completion(events, now_ns=10 * NS_PER_S + 1) is None


class TestTransportVerdict:
    def _run(self, harness: Harness, outcome: str | None) -> tuple[dict[str, Any], Path]:
        def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
            if now >= 1 and not list(turn_dir.glob("UserPromptSubmit-*")):
                hook(turn_dir, "UserPromptSubmit", 1)
            if now >= 8 and not list(turn_dir.glob("Stop-*")):
                hook(turn_dir, "Stop", 8, last_assistant_message="답", stop_hook_active=False)
            if outcome and now >= 8.3 and not list(turn_dir.glob("StopOutcome-*")):
                hook(turn_dir, "StopOutcome", 8.3, outcome=outcome, stop_hook_active=False, last_assistant_message="답")

        harness.on_read = on_read
        return json.loads(harness.run().stdout), harness.turn_dirs[0]

    def test_allow_ends_the_tail_wait_in_a_fraction_of_the_grace(self, harness: Harness) -> None:
        result, _ = self._run(harness, "allow")
        assert tail_of(result)["completion_wait_sec"] < 1.0

    def test_no_verdict_still_waits_the_grace(self, harness: Harness) -> None:
        result, _ = self._run(harness, None)
        assert tail_of(result)["completion_wait_sec"] == pytest.approx(2.0, abs=0.05)

    def test_turn_dir_reaches_the_hook_through_the_env(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen: list[dict[str, str]] = []
        factory = harness.factory

        def spy(argv: list[str], env: Any, cwd: str) -> Any:
            seen.append(dict(env))
            return factory(argv, env, cwd)

        monkeypatch.setattr(harness, "factory", spy)
        self._run(harness, "allow")
        assert seen[0][STOP_OUTCOME_ENV] == str(harness.turn_dirs[0])


HOOK_WAIT_S = 185.0
WAITS = StopWaits(verdict_wait_s=HOOK_WAIT_S)


class TestLateVerdictWait:
    """With the finish hook registered the Stop is decided by its verdict, not by the 2 s grace."""

    def test_slow_allow_completes_when_it_lands(self) -> None:
        events = _events(10 * NS_PER_S, last_assistant_message="답")
        assert decide_completion(events, now_ns=13 * NS_PER_S, waits=WAITS) is None
        assert grace_remaining_s(events, now_ns=13 * NS_PER_S, verdict_wait_s=HOOK_WAIT_S) == pytest.approx(182.0)
        events.append(_verdict(13 * NS_PER_S, "allow", last_assistant_message="답"))
        done = decide_completion(events, now_ns=13 * NS_PER_S, waits=WAITS)
        assert done is not None and not done.verdict_timed_out

    def test_slow_block_keeps_the_turn_open_until_the_continuation(self) -> None:
        events = [*_events(10 * NS_PER_S), _verdict(13 * NS_PER_S, "block")]
        assert decide_completion(events, now_ns=60 * NS_PER_S, waits=WAITS) is None
        assert grace_remaining_s(events, now_ns=60 * NS_PER_S, verdict_wait_s=HOOK_WAIT_S) is None
        events.append(HookEvent("Stop", 70 * NS_PER_S, {"prompt_id": "p1", "stop_hook_active": True}))
        assert decide_completion(events, now_ns=70 * NS_PER_S, waits=WAITS) is not None

    def test_not_registered_keeps_the_grace(self) -> None:
        events = _events(10 * NS_PER_S)
        done = decide_completion(events, now_ns=12 * NS_PER_S)
        assert done is not None and not done.verdict_timed_out

    def test_no_verdict_falls_back_after_the_wait_cap(self) -> None:
        events = _events(10 * NS_PER_S)
        assert decide_completion(events, now_ns=194 * NS_PER_S, waits=WAITS) is None
        done = decide_completion(events, now_ns=195 * NS_PER_S, waits=WAITS)
        assert done is not None and done.reason == "stop" and done.verdict_timed_out

    def test_deferred_hook_uses_the_grace(self) -> None:
        events = [*_events(10 * NS_PER_S), _verdict(11, "defer")]
        done = decide_completion(events, now_ns=12 * NS_PER_S, waits=WAITS)
        assert done is not None and not done.verdict_timed_out


class TestTransportLateVerdict:
    def _run(
        self, harness: Harness, *, registered: bool, verdict_at: float | None, outcome: str = "allow",
        continuation_at: float | None = None,
    ) -> dict[str, Any]:
        harness.finish_hook_timeout = 180.0 if registered else None

        def on_read(turn_dir: Path, now: float, backend: FakePtyBackend) -> None:
            if now >= 1 and not list(turn_dir.glob("UserPromptSubmit-*")):
                hook(turn_dir, "UserPromptSubmit", 1)
            if now >= 8 and not list(turn_dir.glob("Stop-8*")):
                hook(turn_dir, "Stop", 8, last_assistant_message="답", stop_hook_active=False)
            if verdict_at is not None and now >= verdict_at and not list(turn_dir.glob("StopOutcome-*")):
                hook(turn_dir, "StopOutcome", verdict_at, outcome=outcome, stop_hook_active=False,
                     last_assistant_message="답")
            if continuation_at is not None and now >= continuation_at and not list(turn_dir.glob("Stop-9*")):
                hook(turn_dir, "Stop", continuation_at, last_assistant_message="고친 답", stop_hook_active=True)

        harness.on_read = on_read
        return json.loads(harness.run(timeout=1000.0).stdout)

    def test_slow_allow_completes_at_the_verdict_not_the_grace(self, harness: Harness) -> None:
        result = self._run(harness, registered=True, verdict_at=11.0)
        assert tail_of(result)["completion_wait_sec"] == pytest.approx(3.0, abs=0.3)

    def test_slow_block_continues_to_the_second_stop(self, harness: Harness) -> None:
        result = self._run(
            harness, registered=True, verdict_at=11.0, outcome="block", continuation_at=95.0,
        )
        assert result["result"] == "고친 답"
        assert result["interactive"]["stop_hook_active"] is True

    def test_not_registered_completes_on_the_grace_before_a_late_verdict(self, harness: Harness) -> None:
        result = self._run(harness, registered=False, verdict_at=11.0)
        assert tail_of(result)["completion_wait_sec"] == pytest.approx(2.0, abs=0.2)

    def test_verdict_never_arrives_falls_back_after_the_cap(
        self, harness: Harness, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level("WARNING"):
            result = self._run(harness, registered=True, verdict_at=None)
        assert tail_of(result)["completion_wait_sec"] == pytest.approx(185.0, abs=0.3)
        assert any("판정이" in record.getMessage() for record in caplog.records)
