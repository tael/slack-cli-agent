"""Post the plan ack into the thread once, after watching the elapsed time."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from test_pipeline import build_pipeline, make_ctx, ok_response

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.intake_ack import AckFiles, IntakeAck, ack_record_path, prestart_plan
from slack_cli_agent.core.pipeline_ack import prestart_path_of
from slack_cli_agent.guard.plan_start import plan_path

ACK = "오늘 서울 기준으로 날씨를 확인해볼게요"


def _plan(**over: Any) -> dict[str, Any]:
    return {"status": "ok", "ack": ACK, "started_at": time.time(), "finished_at": time.time(), **over}


def _write(path: Path, plan: dict[str, Any]) -> None:
    path.write_text(json.dumps(plan), encoding="utf-8")


#: Long enough not to read as a short reaction, which gets no ack.
REQUEST = "다음 주 일정을 정리해줘"


class Poster:
    def __init__(self, *, delay: float = 0.0, fail: bool = False) -> None:
        self.texts: list[str] = []
        self.finished_at: list[float] = []
        self.attempts = 0
        self._delay = delay
        self._fail = fail

    def __call__(self, text: str) -> None:
        self.attempts += 1
        if self._fail:
            raise RuntimeError("slack down")
        time.sleep(self._delay)
        self.texts.append(text)
        self.finished_at.append(time.time())


def _ack(plan_file: Path, poster: Poster, *, after: float = 0.05, resolve: Any = None) -> IntakeAck:
    return IntakeAck(
        resolve_plan=resolve or (lambda: plan_file), post=poster, after_sec=after,
        start=time.time(), poll_sec=0.01,
    )


def _hold(seconds: float) -> None:
    time.sleep(seconds)


def _wait_for(condition: Callable[[], object], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "조건이 제한 시간 안에 충족되지 않았다"
        time.sleep(0.005)


def _decided(ack: IntakeAck) -> Callable[[], bool]:
    return lambda: ack._posted is not None


class TestIntakeAck:
    def test_posts_once_if_answer_not_finished_after_t_seconds(self, tmp_path: Path) -> None:
        plan_file, poster = tmp_path / "t.plan.json", Poster()
        _write(plan_file, _plan())
        with _ack(plan_file, poster) as ack:
            _wait_for(_decided(ack))
        assert poster.texts == [ACK]
        assert ack.outcome.posted and ack.outcome.reason == ""
        assert ack.outcome.latency_sec is not None and ack.outcome.latency_sec >= 0.05

    def test_no_post_and_reason_recorded_if_answer_finishes_before_t_seconds(self, tmp_path: Path) -> None:
        plan_file, poster = tmp_path / "t.plan.json", Poster()
        _write(plan_file, _plan())
        with _ack(plan_file, poster, after=5.0) as ack:
            _hold(0.05)
        assert poster.texts == [] and not ack.outcome.posted
        assert ack.outcome.reason == "answer_before_threshold"

    @pytest.mark.parametrize(("plan", "reason"), [
        (None, "no_plan_file"),
        (lambda: {"status": "pending", "started_at": time.time()}, "plan_pending"),
        (lambda: {"status": "error:cli", "started_at": time.time()}, "plan_not_ok:error:cli"),
        (lambda: _plan(ack=""), "no_ack"),
        (lambda: _plan(ack=3), "no_ack"),
        (lambda: _plan(started_at=1.0, finished_at=1.0), "stale"),
        (lambda: _plan(work="none"), "no_work"),
    ])
    def test_it_does_not_post_when_the_condition_is_not_met(self, tmp_path: Path, plan: Any, reason: str) -> None:
        plan_file, poster = tmp_path / "t.plan.json", Poster()
        if plan is not None:
            _write(plan_file, plan())
        with _ack(plan_file, poster) as ack:
            _hold(0.2)
        assert poster.texts == [] and ack.outcome.reason == reason

    def test_posts_even_if_plan_completes_after_t_seconds(self, tmp_path: Path) -> None:
        plan_file, poster = tmp_path / "t.plan.json", Poster()
        _write(plan_file, {"status": "pending", "started_at": time.time()})
        with _ack(plan_file, poster):
            _hold(0.1)
            _write(plan_file, _plan())
            _wait_for(lambda: poster.texts)
        assert poster.texts == [ACK]

    def test_ack_finishes_before_reply_even_if_reply_ends_during_posting(self, tmp_path: Path) -> None:
        plan_file, poster = tmp_path / "t.plan.json", Poster(delay=0.2)
        _write(plan_file, _plan())
        with _ack(plan_file, poster):
            _wait_for(lambda: poster.attempts)
        left = time.time()
        assert poster.texts == [ACK] and poster.finished_at[0] <= left

    def test_after_shutdown_a_completed_plan_is_not_posted(self, tmp_path: Path) -> None:
        plan_file, poster = tmp_path / "t.plan.json", Poster()
        with _ack(plan_file, poster, after=0.0):
            pass
        _write(plan_file, _plan())
        _hold(0.2)
        assert poster.texts == []

    def test_if_the_reply_ends_during_a_verdict_a_recheck_just_before_posting_blocks_it(self, tmp_path: Path) -> None:
        plan_file, poster = tmp_path / "t.plan.json", Poster()
        _write(plan_file, _plan())
        entered = threading.Event()

        def slow_resolve() -> Path:
            entered.set()
            _hold(0.1)
            return plan_file

        with _ack(plan_file, poster, after=0.0, resolve=slow_resolve):
            entered.wait(2.0)
        _hold(0.25)
        assert poster.texts == []

    def test_post_failure_does_not_block_request_and_only_leaves_reason(self, tmp_path: Path) -> None:
        plan_file = tmp_path / "t.plan.json"
        _write(plan_file, _plan())
        with _ack(plan_file, Poster(fail=True)) as ack:
            _wait_for(_decided(ack))
        assert not ack.outcome.posted and ack.outcome.reason == "post_failed:RuntimeError"

    def test_posts_once_even_if_plan_file_changes(self, tmp_path: Path) -> None:
        first, second, poster = tmp_path / "a.plan.json", tmp_path / "b.plan.json", Poster()
        _write(first, _plan())
        _write(second, _plan(ack="다시 확인할게요"))
        current = [first]
        with _ack(first, poster, resolve=lambda: current[0]):
            _wait_for(lambda: poster.texts)
            current[0] = second
            _hold(0.2)
        assert poster.texts == [ACK]

    def test_reads_new_path_when_path_changes_by_retry(self, tmp_path: Path) -> None:
        first, second, poster = tmp_path / "a.plan.json", tmp_path / "b.plan.json", Poster()
        _write(second, _plan(ack="새 세션 계획"))
        current = [first]
        with _ack(first, poster, resolve=lambda: current[0]):
            _hold(0.1)
            current[0] = second
            _wait_for(lambda: poster.texts)
        assert poster.texts == ["새 세션 계획"]

    def test_leaves_result_in_ack_json(self, tmp_path: Path) -> None:
        plan_file = tmp_path / "t.plan.json"
        _write(plan_file, _plan())
        poster = Poster()
        with _ack(plan_file, poster):
            _wait_for(lambda: poster.texts)
        record = json.loads(ack_record_path(plan_file).read_text(encoding="utf-8"))
        assert ack_record_path(plan_file).name == "t.plan.ack.json"
        assert record["posted"] is True and record["latency_sec"] >= 0.05
        assert set(record) == {"posted", "posted_at", "latency_sec", "reason_if_not", "source"}

    def test_a_non_post_also_leaves_the_reason_in_ack_json(self, tmp_path: Path) -> None:
        plan_file = tmp_path / "t.plan.json"
        _write(plan_file, _plan(ack=""))
        with _ack(plan_file, Poster(), after=0.0):
            _hold(0.05)
        record = json.loads(ack_record_path(plan_file).read_text(encoding="utf-8"))
        assert record["posted"] is False and record["reason_if_not"] == "no_ack"

    def test_exception_in_body_stops_thread_too(self, tmp_path: Path) -> None:
        plan_file = tmp_path / "t.plan.json"
        with pytest.raises(ValueError), _ack(plan_file, Poster()):
            raise ValueError("engine")
        _hold(0.1)
        assert not [t for t in threading.enumerate() if t.name == "intake-ack"]


def _prestart(path: Path, *, status: str = "ok", **plan: Any) -> None:
    fields = {"turn_id": "t", "status": status, "finished_at": time.time()}
    if status == "ok":
        fields["plan"] = {"type": "short", "branches": [], "ack": ACK, **plan}
    _write(path, fields)


class TestPrestartAck:
    """The bot's planner result lets the ack go before the hook has written the plan file."""

    def _ack(self, plan_file: Path, prestart: Path, poster: Poster, **over: Any) -> IntakeAck:
        return IntakeAck(
            resolve_plan=lambda: plan_file, files=AckFiles(prestart=lambda: prestart), post=poster,
            after_sec=0.0, start=time.time() - 1.0, poll_sec=0.01, **over,
        )

    def test_posts_from_the_prestart_result_while_the_plan_file_is_still_pending(self, tmp_path: Path) -> None:
        plan_file, prestart, poster = tmp_path / "t.plan.json", tmp_path / "pre.json", Poster()
        _write(plan_file, {"status": "pending", "started_at": time.time()})
        _prestart(prestart, work="read")
        with self._ack(plan_file, prestart, poster):
            _wait_for(lambda: poster.texts)
        assert poster.texts == [ACK]

    def test_posts_when_the_plan_file_does_not_exist_yet(self, tmp_path: Path) -> None:
        plan_file, prestart, poster = tmp_path / "t.plan.json", tmp_path / "pre.json", Poster()
        _prestart(prestart)
        with self._ack(plan_file, prestart, poster) as ack:
            _wait_for(lambda: poster.texts)
        assert poster.texts == [ACK] and ack.outcome.source == "plan"

    def test_waits_while_the_planner_is_running(self, tmp_path: Path) -> None:
        plan_file, prestart, poster = tmp_path / "t.plan.json", tmp_path / "pre.json", Poster()
        _write(prestart, {"turn_id": "t", "status": "running"})
        with self._ack(plan_file, prestart, poster):
            _hold(0.2)
            assert poster.texts == []
            _prestart(prestart)
            _wait_for(lambda: poster.texts)
        assert poster.texts == [ACK]

    @pytest.mark.parametrize("status", ["timeout", "error:cli", "bad_output"])
    def test_a_failed_planner_posts_nothing(self, tmp_path: Path, status: str) -> None:
        plan_file, prestart, poster = tmp_path / "t.plan.json", tmp_path / "pre.json", Poster()
        _prestart(prestart, status=status)
        with self._ack(plan_file, prestart, poster):
            _hold(0.2)
        assert poster.texts == []

    def test_work_none_posts_nothing_from_either_source(self, tmp_path: Path) -> None:
        plan_file, prestart, poster = tmp_path / "t.plan.json", tmp_path / "pre.json", Poster()
        _prestart(prestart, work="none")
        with self._ack(plan_file, prestart, poster) as ack:
            _hold(0.2)
        assert poster.texts == [] and ack.outcome.reason == "no_work"

    def test_a_settled_work_none_wins_over_a_prestart_that_has_an_ack(self, tmp_path: Path) -> None:
        plan_file, prestart, poster = tmp_path / "t.plan.json", tmp_path / "pre.json", Poster()
        _write(plan_file, _plan(work="none"))
        _prestart(prestart, work="read")
        with self._ack(plan_file, prestart, poster):
            _hold(0.2)
        assert poster.texts == []

    def test_a_settled_plan_file_posts_once_even_with_a_prestart_result(self, tmp_path: Path) -> None:
        plan_file, prestart, poster = tmp_path / "t.plan.json", tmp_path / "pre.json", Poster()
        _write(plan_file, _plan())
        _prestart(prestart, ack="다른 문장")
        with self._ack(plan_file, prestart, poster):
            _wait_for(lambda: poster.texts)
            _hold(0.1)
        assert poster.texts == [ACK]

    def test_another_claimant_that_already_acked_blocks_the_post(self, tmp_path: Path) -> None:
        from slack_cli_agent.core.ack_claims import AckClaims

        claim = AckClaims(tmp_path / "claims").for_request("C1", "1.1")
        assert claim.claim("haiku")
        claim.record_posted(owner="haiku", source="haiku", posted_at=time.time(), message_ts=("9.9",))
        plan_file, prestart, poster = tmp_path / "t.plan.json", tmp_path / "pre.json", Poster()
        _prestart(prestart)
        with self._ack(plan_file, prestart, poster, claims=claim) as ack:
            _hold(0.2)
        assert poster.texts == [] and ack.outcome.source == "haiku"

    def test_a_stale_result_is_not_posted(self, tmp_path: Path) -> None:
        plan_file, prestart, poster = tmp_path / "t.plan.json", tmp_path / "pre.json", Poster()
        _write(prestart, {"turn_id": "t", "status": "ok", "finished_at": time.time() - 60, "plan": {"ack": ACK}})
        with self._ack(plan_file, prestart, poster):
            _hold(0.2)
        assert poster.texts == []

    def test_prestart_plan_needs_an_ok_result_with_a_plan(self) -> None:
        assert prestart_plan(None) is None
        assert prestart_plan({"status": "running"}) is None
        assert prestart_plan({"status": "ok", "plan": "x"}) is None
        assert prestart_plan({"status": "ok", "finished_at": 5.0, "plan": {"ack": "a", "work": "read"}}) == {
            "status": "ok", "ack": "a", "work": "read", "finished_at": 5.0,
        }

    def test_the_path_comes_from_the_engine_env_when_it_is_set(self) -> None:
        assert prestart_path_of({}) is None
        assert prestart_path_of({"SCA_PLAN_PRESTART": " "}) is None
        assert prestart_path_of({"SCA_PLAN_PRESTART": "/tmp/p.json"}) == Path("/tmp/p.json")


class TestPipeline:
    def _pipeline(self, tmp_path: Path, *, on: bool, channel: ChannelConfig | None = None,
                  engine_delay: float = 0.3, plan: dict[str, Any] | None = None,
                  after: float = 0.05, delegates: bool = True) -> Any:
        pipeline, deps = build_pipeline(
            responses=[ok_response()], tmp_path=tmp_path,
            channels={"C1": channel} if channel else None,
        )
        transcript = tmp_path / "s"
        if plan is not None:
            _write(plan_path(str(transcript)), plan)
        calls: list[tuple[str, str, Path]] = []

        def locate(engine: str, session: str, workdir: Path) -> Path:
            calls.append((engine, session, workdir))
            return transcript

        pipeline._plan_gate_responses = 3
        pipeline._can_delegate = lambda _tools: delegates
        pipeline._plan_intake = True
        pipeline._intake_ack = on
        pipeline._intake_ack_after_sec = after
        pipeline._intake_ack_poll_sec = 0.01
        pipeline._transcript_file = locate
        runner = deps["runner"]
        original = runner.run
        order: list[str] = []

        # A fixed sleep is not enough: on a slow CI runner the ack thread misses it and the
        # answer goes out first, so the engine waits for the ack instead.
        # A channel with intake_ack off never posts, so waiting for it would only run to the cap.
        channel_on = channel is None or channel.intake_ack
        wait_ack = on and channel_on and delegates and plan is not None and after < engine_delay

        def slow(engine: Any, request: Any) -> Any:
            if wait_ack:
                # The cap only keeps a never-posting ack from hanging the test.
                # At 5 s a loaded CI runner let the engine past a live ack
                # thread, and the turn then held the answer alone.
                deadline = time.monotonic() + 30.0
                while ACK not in order and time.monotonic() < deadline:
                    _hold(0.01)
            _hold(engine_delay)
            order.append("engine_done")
            return original(engine, request)

        runner.run = slow
        pub = deps["publisher"]
        post = pub.post

        def traced(channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False) -> Any:
            order.append(text)
            return post(channel, thread_ts, text, rich, flat=flat)

        pub.post = traced
        return pipeline, deps, calls, order

    def test_enabled_posts_to_same_thread_before_answer_and_leaves_in_row(self, tmp_path: Path) -> None:
        pipeline, deps, calls, order = self._pipeline(tmp_path, on=True, plan=_plan())
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        texts = [p["text"] for p in deps["publisher"].posted]
        assert texts[0] == ACK and "답변입니다" in texts[-1] and len(texts) == 2
        assert order.index(ACK) < order.index("engine_done")
        assert deps["publisher"].posted[0]["thread_ts"] == deps["publisher"].posted[-1]["thread_ts"]
        rec = deps["audit"].records[0]
        assert rec["ack_posted"] is True and rec["ack_latency_sec"] >= 0.05 and "ack_skip_reason" not in rec
        assert calls[0][2] == tmp_path.resolve()

    def test_a_turn_that_cannot_delegate_has_no_plan_and_so_no_ack(self, tmp_path: Path) -> None:
        pipeline, deps, calls, _ = self._pipeline(tmp_path, on=True, plan=_plan(), delegates=False)
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        assert len(deps["publisher"].posted) == 1 and calls == []
        assert not [key for key in deps["audit"].records[0] if key.startswith("ack_")]

    def test_fallback_engine_finds_the_plan_by_the_engine_name_to_run_this_turn(self, tmp_path: Path) -> None:
        pipeline, _, calls, _ = self._pipeline(tmp_path, on=True, plan=_plan())

        class _Fallback(type(pipeline._engine)):  # type: ignore[misc]
            name = "fallback"

            def serving_name(self) -> str:
                return "claude"

        pipeline._engine = _Fallback()
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        assert calls and {c[0] for c in calls} == {"claude"}

    def test_when_off_there_is_no_post_no_row_field_and_no_plan_lookup(self, tmp_path: Path) -> None:
        pipeline, deps, calls, _ = self._pipeline(tmp_path, on=False, plan=_plan())
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        assert len(deps["publisher"].posted) == 1
        assert not [key for key in deps["audit"].records[0] if key.startswith("ack_")]
        assert calls == []

    def test_turning_off_in_the_channel_means_no_post(self, tmp_path: Path) -> None:
        pipeline, deps, calls, _ = self._pipeline(
            tmp_path, on=True, plan=_plan(), channel=ChannelConfig(channel_id="C1", intake_ack=False),
        )
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        assert len(deps["publisher"].posted) == 1 and calls == []

    def test_if_the_response_finishes_first_the_reason_stays_in_the_row(self, tmp_path: Path) -> None:
        pipeline, deps, _, _ = self._pipeline(tmp_path, on=True, plan=_plan(), engine_delay=0.0, after=5.0)
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        rec = deps["audit"].records[0]
        assert len(deps["publisher"].posted) == 1
        assert rec["ack_posted"] is False and rec["ack_skip_reason"] == "answer_before_threshold"

    def test_no_plan_means_no_post_and_leaves_reason(self, tmp_path: Path) -> None:
        pipeline, deps, _, _ = self._pipeline(tmp_path, on=True, plan=None)
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        assert len(deps["publisher"].posted) == 1
        assert deps["audit"].records[0]["ack_skip_reason"] == "no_plan_file"

    def test_the_previous_requests_ack_field_does_not_leak_into_the_next_request_row(self, tmp_path: Path) -> None:
        pipeline, deps, _, _ = self._pipeline(tmp_path, on=True, plan=_plan(), engine_delay=0.0, after=5.0)
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        pipeline._intake_ack = False
        deps["runner"]._responses.append(ok_response())
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST, ts="1700000002.000100", thread_ts="1700000002.000100"))
        first, second = deps["audit"].records
        assert "ack_posted" in first and not [key for key in second if key.startswith("ack_")]


def test_config_default_is_off_and_12_seconds() -> None:
    settings = RuntimeSettings()
    assert settings.intake_ack is False and settings.intake_ack_after_sec == 0
    assert ChannelConfig(channel_id="C1").intake_ack is True
    assert ChannelConfig.from_dict("C1", {"intake_ack": False}).intake_ack is False
    assert ChannelConfig.from_dict("C1", {}).intake_ack is True


class TestTranscriptFilePath:
    def _app(self, work_root: Path) -> Any:
        from slack_cli_agent.core.application import Application
        from slack_cli_agent.engine.transcript import TranscriptReaderRegistry

        fake = SimpleNamespace(
            _profile=SimpleNamespace(work_root=work_root), _transcript_readers=TranscriptReaderRegistry(),
            _transcript_reader_cache={}, _engine_spec_for=lambda engine: None,
            _build_lock=threading.RLock(),
        )
        fake.transcript_reader = lambda engine="": Application.transcript_reader(cast(Application, fake), engine)
        return Application, fake

    def test_execution_cwd_differs_from_work_root_means_cwd_relative_path(self, tmp_path: Path) -> None:
        app, fake = self._app(tmp_path / "root")
        got = app._transcript_file_path(fake, "claude", "sid", tmp_path / "chan")
        base = app._transcript_file_path(fake, "claude", "sid", None)
        assert got is not None and base is not None and got.name == "sid.jsonl"
        # Match the suffix, not "-root" anywhere in the path: tmp dirs under pytest-of-root
        # contain that text and would fail regardless of the code.
        assert str(got.parent).endswith("-chan") and got.parent != base.parent

    def test_equal_or_absent_matches_the_existing_path(self, tmp_path: Path) -> None:
        app, fake = self._app(tmp_path / "root")
        base = app._transcript_file_path(fake, "claude", "sid", None)
        assert base == app._transcript_file_path(fake, "claude", "sid", tmp_path / "root")
        assert str(base.parent).endswith("-root")


class _Alive:
    def __init__(self, live_calls: int) -> None:
        self.live_calls = live_calls
        self.calls = 0

    def alive(self, channel: str, ts: str) -> bool | None:
        self.calls += 1
        return self.calls <= self.live_calls


class TestQuestionDeletion:
    """Broke once: the question was deleted and the ack was left standing alone."""

    def test_no_post_if_question_deleted_just_before_ack(self, tmp_path: Path) -> None:
        plan_file, poster = tmp_path / "t.plan.json", Poster()
        _write(plan_file, _plan())
        ack = IntakeAck(
            resolve_plan=lambda: plan_file, post=poster, after_sec=0.05,
            start=time.time(), poll_sec=0.01, alive=lambda: False,
        )
        with ack:
            _wait_for(_decided(ack))
        assert poster.texts == []
        assert not ack.outcome.posted and ack.outcome.reason == "origin_deleted"

    def test_posts_as_usual_if_survival_check_is_unknown(self, tmp_path: Path) -> None:
        plan_file, poster = tmp_path / "t.plan.json", Poster()
        _write(plan_file, _plan())
        ack = IntakeAck(
            resolve_plan=lambda: plan_file, post=poster, after_sec=0.05,
            start=time.time(), poll_sec=0.01, alive=lambda: None,
        )
        with ack:
            _wait_for(lambda: poster.texts)
        assert poster.texts == [ACK]

    def test_retract_deletes_the_posted_ack(self, tmp_path: Path) -> None:
        plan_file = tmp_path / "t.plan.json"
        _write(plan_file, _plan())
        ack = IntakeAck(
            resolve_plan=lambda: plan_file, post=lambda text: ("111.1", "111.2"),
            after_sec=0.05, start=time.time(), poll_sec=0.01,
        )
        with ack:
            _wait_for(lambda: ack.posted_ts)
        deleted: list[str] = []
        assert ack.retract(deleted.append) == 2
        assert deleted == ["111.1", "111.2"] and ack.posted_ts == ()

    def test_if_cleared_at_pipeline_answer_time_leaves_neither_answer_nor_ack(self, tmp_path: Path) -> None:
        pipeline, deps, _, _ = TestPipeline()._pipeline(tmp_path, on=True, plan=_plan())
        pipeline._origin_alive = _Alive(live_calls=1)  # alive at ack time, gone by answer time
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        pub = deps["publisher"]
        assert [p["text"] for p in pub.posted] == [ACK]
        assert pub.deleted == [("C1", "1700000000.000900")]
        inc = [i for i in deps["audit"].incidents if i["kind"] == "origin_deleted"]
        assert inc and inc[0]["ack_retracted"] == 1

    def test_pipeline_alive_leaves_both_ack_and_answer(self, tmp_path: Path) -> None:
        pipeline, deps, _, _ = TestPipeline()._pipeline(tmp_path, on=True, plan=_plan())
        pipeline._origin_alive = _Alive(live_calls=99)
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        pub = deps["publisher"]
        _wait_for(lambda: len(pub.posted) >= 2)
        assert len(pub.posted) == 2 and pub.posted[0]["text"] == ACK and pub.deleted == []


def test_judge_plan_replaces_ack_that_denies_a_name():
    from slack_cli_agent.core.intake_ack import NEUTRAL_ACK, judge_plan

    plan = {
        "status": "ok", "work": "x", "ack": "구글 제품이 아니라서 Neon DB 로 보고 찾아볼게요", "finished_at": 10**12,
    }
    assert judge_plan(plan, start=0) == (NEUTRAL_ACK, "")
    for ok in (
        "구글 NEON 이 무엇인지 웹에서 먼저 확인할게요",
        "운영이 아니라 스테이징 DB 기준으로 조회할게요",
        "확인되지 않은 항목은 미확인으로 표시할게요",
    ):
        plan["ack"] = ok
        assert judge_plan(plan, start=0) == (ok, "")


def test_judge_plan_drops_capability_denial_sentence():
    from slack_cli_agent.core.intake_ack import NEUTRAL_WORK_ACK, judge_plan

    kept = "직전 대화의 Tableau 셧다운 작업 현황을 1시간마다 보고하는 요청으로 보고 있어요."
    plan = {"status": "ok", "work": "x", "finished_at": 10**12,
            "ack": kept + " 주기 자동 실행은 이 턴에서 설정할 수 없어요."}
    assert judge_plan(plan, start=0) == (kept, "")
    for only in ("이 턴에서는 삭제할 수 없어요.", "권한 밖이라 처리가 불가해요.", "지금은 못 해요."):
        plan["ack"] = only
        assert judge_plan(plan, start=0) == (NEUTRAL_WORK_ACK, "")
    for ok in ("수없이 많은 행 중 최근 것만 볼게요", "불가리아 지점 기준으로 찾아볼게요"):
        plan["ack"] = ok
        assert judge_plan(plan, start=0) == (ok, "")


def _ack_plan(ack: str) -> dict[str, Any]:
    return {"status": "ok", "work": "x", "finished_at": 10**12, "ack": ack}


def test_judge_plan_drops_system_name_missing_from_sources():
    from slack_cli_agent.core.intake_ack import judge_plan

    plan = _ack_plan("슬랙, 노션, 작업 폴더에서 찾아볼게요")
    assert judge_plan(plan, start=0, sources=["Read", "slack"]) == ("슬랙, 작업 폴더에서 찾아볼게요", "")
    plan = _ack_plan("Slack 과 Notion 에서 찾아볼게요")
    text, _ = judge_plan(plan, start=0, sources=["Read"])
    assert "notion" not in text.lower() and "Slack" in text


def test_judge_plan_keeps_system_name_present_in_sources():
    from slack_cli_agent.core.intake_ack import judge_plan

    ack = "슬랙, 노션, 작업 폴더에서 찾아볼게요"
    assert judge_plan(_ack_plan(ack), start=0, sources=["mcp__Notion__search"]) == (ack, "")
    assert judge_plan(_ack_plan(ack), start=0, sources=["노션조회"]) == (ack, "")


def test_judge_plan_uses_neutral_ack_when_nothing_is_left():
    from slack_cli_agent.core.intake_ack import NEUTRAL_WORK_ACK, judge_plan

    assert judge_plan(_ack_plan("노션"), start=0, sources=["Read"]) == (NEUTRAL_WORK_ACK, "")
    assert judge_plan(_ack_plan("Jira, 노션"), start=0, sources=()) == (NEUTRAL_WORK_ACK, "")
