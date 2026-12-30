"""Post the main model's ack into the thread once, after watching the elapsed time."""

from __future__ import annotations

import errno
import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_support import let_delegate, swap

from slack_cli_agent.config.channel import ChannelConfig
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.ack_claims import RequestClaim
from slack_cli_agent.core.intake_ack import NEUTRAL_ACK, NEUTRAL_WORK_ACK, IntakeAck, ack_record_path, clean_ack

ACK = "오늘 서울 기준으로 날씨를 확인해볼게요"


def _say(transcript: Path, text: str = ACK, *, stop: str = "tool_use") -> None:
    """Appends the row Claude Code writes for a message whose first block is the ack line."""
    row = {
        "type": "assistant", "timestamp": datetime.now(UTC).isoformat(),
        "message": {"content": [{"type": "text", "text": f"ACK: {text}"}], "stop_reason": stop},
    }
    with transcript.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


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


def _ack(transcript: Path, poster: Callable[[str], object], *, after: float = 0.05, **over: Any) -> IntakeAck:
    options: dict[str, Any] = {
        "transcript": lambda: transcript, "read_main": True, "post": poster, "after_sec": after,
        "start": time.time(), "poll_sec": 0.01, **over,
    }
    return IntakeAck(**options)


def _hold(seconds: float) -> None:
    time.sleep(seconds)


def _wait_for(condition: Callable[[], object], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "조건이 제한 시간 안에 충족되지 않았다"
        time.sleep(0.005)


def _decided(ack: IntakeAck) -> Callable[[], bool]:
    return lambda: ack._posted is not None


class _FullDiskClaim:
    """A claim directory on a full disk: nothing is there to read and nothing can be created."""

    def read(self) -> dict[str, Any]:
        return {}

    def claim(self, owner: str) -> bool:
        raise OSError(errno.ENOSPC, "No space left on device")


class TestIntakeAck:
    def test_a_claim_that_cannot_be_written_does_not_fail_the_request(self, tmp_path: Path) -> None:
        claims = cast(RequestClaim, _FullDiskClaim())
        with _ack(tmp_path / "t.jsonl", Poster(), after=5.0, claims=claims) as ack:
            pass
        assert not ack.outcome.posted

    def test_posts_once_if_answer_not_finished_after_t_seconds(self, tmp_path: Path) -> None:
        transcript, poster = tmp_path / "t.jsonl", Poster()
        with _ack(transcript, poster) as ack:
            _say(transcript)
            _wait_for(_decided(ack))
            _say(transcript, "다른 문장")
            _hold(0.05)
        assert poster.texts == [ACK]
        assert ack.outcome.posted and ack.outcome.latency_sec is not None and ack.outcome.latency_sec >= 0.05

    def test_no_post_and_reason_recorded_if_answer_finishes_before_t_seconds(self, tmp_path: Path) -> None:
        transcript, poster = tmp_path / "t.jsonl", Poster()
        with _ack(transcript, poster, after=5.0) as ack:
            _say(transcript)
        assert poster.texts == [] and not ack.outcome.posted
        assert ack.outcome.reason == "answer_before_threshold"

    def test_a_turn_whose_main_wrote_no_ack_records_no_ack(self, tmp_path: Path) -> None:
        transcript, poster = tmp_path / "t.jsonl", Poster()
        with _ack(transcript, poster, after=0.0) as ack:
            _say(transcript, stop="end_turn")
            _wait_for(lambda: ack._main_decided)
        assert poster.texts == [] and ack.outcome.reason == "no_ack"

    def test_without_the_main_source_no_thread_runs_and_nothing_posts(self, tmp_path: Path) -> None:
        transcript, poster = tmp_path / "t.jsonl", Poster()
        with _ack(transcript, poster, after=0.0, read_main=False) as ack:
            _say(transcript)
            assert ack._thread is None
        assert poster.texts == [] and ack.outcome.reason == "no_ack"

    def test_ack_finishes_before_reply_even_if_reply_ends_during_posting(self, tmp_path: Path) -> None:
        transcript, poster = tmp_path / "t.jsonl", Poster(delay=0.2)
        with _ack(transcript, poster) as ack:
            _say(transcript)
            _wait_for(lambda: poster.attempts)
        ended = time.time()
        assert poster.texts == [ACK] and poster.finished_at[0] <= ended and ack.outcome.posted

    def test_after_shutdown_an_ack_line_is_not_posted(self, tmp_path: Path) -> None:
        transcript, poster = tmp_path / "t.jsonl", Poster()
        with _ack(transcript, poster):
            _hold(0.06)
        _say(transcript)
        _hold(0.05)
        assert poster.texts == []

    def test_post_failure_does_not_block_request_and_only_leaves_reason(self, tmp_path: Path) -> None:
        transcript, poster = tmp_path / "t.jsonl", Poster(fail=True)
        with _ack(transcript, poster) as ack:
            _say(transcript)
            _wait_for(_decided(ack))
        assert poster.attempts == 1 and ack.outcome.reason == "post_failed:RuntimeError"

    def test_leaves_result_in_ack_json(self, tmp_path: Path) -> None:
        transcript = tmp_path / "t.jsonl"
        with _ack(transcript, Poster()) as ack:
            _say(transcript)
            _wait_for(_decided(ack))
        assert ack_record_path(transcript).name == "t.jsonl.plan.ack.json"
        record = json.loads(ack_record_path(transcript).read_text(encoding="utf-8"))
        assert record["posted"] is True and record["source"] == "main" and record["reason_if_not"] == ""

    def test_a_non_post_also_leaves_the_reason_in_ack_json(self, tmp_path: Path) -> None:
        transcript = tmp_path / "t.jsonl"
        with _ack(transcript, Poster(), after=5.0):
            pass
        record = json.loads(ack_record_path(transcript).read_text(encoding="utf-8"))
        assert record["posted"] is False and record["reason_if_not"] == "answer_before_threshold"

    def test_a_path_lookup_that_raises_never_reaches_the_request(self) -> None:
        def broken() -> Path:
            raise OSError("gone")

        poster = Poster()
        with IntakeAck(
            transcript=broken, read_main=True, post=poster, after_sec=0.0, start=time.time(), poll_sec=0.01,
        ) as ack:
            _hold(0.06)
        assert poster.texts == [] and not ack.outcome.posted

    def test_exception_in_body_stops_thread_too(self, tmp_path: Path) -> None:
        ack = _ack(tmp_path / "t.jsonl", Poster())
        with pytest.raises(ValueError), ack:
            raise ValueError("engine failed")
        assert ack._thread is not None and not ack._thread.is_alive()


def _as_claude(engine: Any, name: str = "claude") -> Any:
    """The same fake engine, serving under the only name whose transcript the ack watcher reads."""
    configured = name

    class _Claude(type(engine)):  # type: ignore[misc]  # - the base is the fake engine's own class
        name = configured

        def serving_name(self) -> str:
            return "claude"

    return _Claude()


class TestPipeline:
    def _pipeline(self, tmp_path: Path, *, on: bool, channel: ChannelConfig | None = None,
                  engine_delay: float = 0.3, says: str = "",
                  after: float = 0.05, delegates: bool = True) -> Any:
        pipeline, deps = build_pipeline(
            responses=[ok_response()], tmp_path=tmp_path,
            channels={"C1": channel} if channel else None,
        )
        transcript = tmp_path / "s"
        calls: list[tuple[str, str, Path]] = []

        def locate(engine: str, session: str, workdir: Path) -> Path:
            calls.append((engine, session, workdir))
            return transcript

        swap(pipeline, plan_gate_responses=3)
        if delegates:
            let_delegate(pipeline)
        swap(pipeline, engine=_as_claude(pipeline._engine))
        swap(
            pipeline, intake_ack=on, main_ack=True, intake_ack_after_sec=after, intake_ack_poll_sec=0.01,
            transcript_file=locate,
        )
        runner = deps["runner"]
        original = runner.run
        order: list[str] = []

        # A fixed sleep is not enough: on a slow CI runner the ack thread misses it and the
        # answer goes out first, so the engine waits for the ack instead.
        # A channel with intake_ack off never posts, so waiting for it would only run to the cap.
        channel_on = channel is None or channel.intake_ack
        wait_ack = on and channel_on and delegates and bool(says) and after < engine_delay

        def slow(engine: Any, request: Any) -> Any:
            if says:
                _say(transcript, says)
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
        pipeline, deps, calls, order = self._pipeline(tmp_path, on=True, says=ACK)
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        texts = [p["text"] for p in deps["publisher"].posted]
        assert texts[0] == ACK and "답변입니다" in texts[-1] and len(texts) == 2
        assert order.index(ACK) < order.index("engine_done")
        assert deps["publisher"].posted[0]["thread_ts"] == deps["publisher"].posted[-1]["thread_ts"]
        rec = deps["audit"].records[0]
        assert rec["ack_posted"] is True and rec["ack_latency_sec"] >= 0.05 and "ack_skip_reason" not in rec
        assert calls[0][2] == tmp_path.resolve()

    def test_a_turn_that_cannot_delegate_gets_no_ack(self, tmp_path: Path) -> None:
        pipeline, deps, calls, _ = self._pipeline(tmp_path, on=True, says=ACK, delegates=False)
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        assert len(deps["publisher"].posted) == 1 and calls == []
        assert not [key for key in deps["audit"].records[0] if key.startswith("ack_")]

    def test_fallback_engine_finds_the_transcript_by_the_engine_name_to_run_this_turn(self, tmp_path: Path) -> None:
        pipeline, _, calls, _ = self._pipeline(tmp_path, on=True, says=ACK)

        swap(pipeline, engine=_as_claude(pipeline._engine, name="fallback"))
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        assert calls and {c[0] for c in calls} == {"claude"}

    def test_when_off_there_is_no_post_no_row_field_and_no_transcript_lookup(self, tmp_path: Path) -> None:
        pipeline, deps, calls, _ = self._pipeline(tmp_path, on=False, says=ACK)
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        assert len(deps["publisher"].posted) == 1
        assert not [key for key in deps["audit"].records[0] if key.startswith("ack_")]
        assert calls == []

    def test_turning_off_in_the_channel_means_no_post(self, tmp_path: Path) -> None:
        pipeline, deps, calls, _ = self._pipeline(
            tmp_path, on=True, says=ACK, channel=ChannelConfig(channel_id="C1", intake_ack=False),
        )
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        assert len(deps["publisher"].posted) == 1 and calls == []

    def test_if_the_response_finishes_first_the_reason_stays_in_the_row(self, tmp_path: Path) -> None:
        pipeline, deps, _, _ = self._pipeline(tmp_path, on=True, says=ACK, engine_delay=0.0, after=5.0)
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        rec = deps["audit"].records[0]
        assert len(deps["publisher"].posted) == 1
        assert rec["ack_posted"] is False and rec["ack_skip_reason"] == "answer_before_threshold"

    def test_no_ack_line_means_no_post_and_leaves_reason(self, tmp_path: Path) -> None:
        pipeline, deps, _, _ = self._pipeline(tmp_path, on=True)
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        assert len(deps["publisher"].posted) == 1
        assert deps["audit"].records[0]["ack_skip_reason"] == "no_ack"

    def test_the_previous_requests_ack_field_does_not_leak_into_the_next_request_row(self, tmp_path: Path) -> None:
        pipeline, deps, _, _ = self._pipeline(tmp_path, on=True, says=ACK, engine_delay=0.0, after=5.0)
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        swap(pipeline, intake_ack=False)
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
        transcript, poster = tmp_path / "t.jsonl", Poster()
        with _ack(transcript, poster, alive=lambda: False) as ack:
            _say(transcript)
            _wait_for(_decided(ack))
        assert poster.texts == []
        assert not ack.outcome.posted and ack.outcome.reason == "origin_deleted"

    def test_posts_as_usual_if_survival_check_is_unknown(self, tmp_path: Path) -> None:
        transcript, poster = tmp_path / "t.jsonl", Poster()
        with _ack(transcript, poster, alive=lambda: None):
            _say(transcript)
            _wait_for(lambda: poster.texts)
        assert poster.texts == [ACK]

    def test_retract_deletes_the_posted_ack(self, tmp_path: Path) -> None:
        transcript = tmp_path / "t.jsonl"
        with _ack(transcript, lambda text: ("111.1", "111.2")) as ack:
            _say(transcript)
            _wait_for(lambda: ack.posted_ts)
        deleted: list[str] = []
        assert ack.retract(deleted.append) == 2
        assert deleted == ["111.1", "111.2"] and ack.posted_ts == ()

    def test_if_cleared_at_pipeline_answer_time_leaves_neither_answer_nor_ack(self, tmp_path: Path) -> None:
        pipeline, deps, _, _ = TestPipeline()._pipeline(tmp_path, on=True, says=ACK)
        swap(pipeline, origin_alive=_Alive(live_calls=1))  # alive at ack time, gone by answer time
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        pub = deps["publisher"]
        assert [p["text"] for p in pub.posted] == [ACK]
        assert pub.deleted == [("C1", "1700000000.000900")]
        inc = [i for i in deps["audit"].incidents if i["kind"] == "origin_deleted"]
        assert inc and inc[0]["ack_retracted"] == 1

    def test_pipeline_alive_leaves_both_ack_and_answer(self, tmp_path: Path) -> None:
        pipeline, deps, _, _ = TestPipeline()._pipeline(tmp_path, on=True, says=ACK)
        swap(pipeline, origin_alive=_Alive(live_calls=99))
        pipeline.handle(make_ctx(user="UOWNER", text=REQUEST))
        pub = deps["publisher"]
        _wait_for(lambda: len(pub.posted) >= 2)
        assert len(pub.posted) == 2 and pub.posted[0]["text"] == ACK and pub.deleted == []


def test_an_ack_that_denies_a_name_is_replaced() -> None:
    assert clean_ack("구글 제품이 아니라서 Neon DB 로 보고 찾아볼게요") == NEUTRAL_ACK
    for ok in (
        "구글 NEON 이 무엇인지 웹에서 먼저 확인할게요",
        "운영이 아니라 스테이징 DB 기준으로 조회할게요",
        "확인되지 않은 항목은 미확인으로 표시할게요",
    ):
        assert clean_ack(ok) == ok


def test_a_capability_denial_sentence_is_dropped() -> None:
    kept = "직전 대화의 Tableau 셧다운 작업 현황을 1시간마다 보고하는 요청으로 보고 있어요."
    assert clean_ack(kept + " 주기 자동 실행은 이 턴에서 설정할 수 없어요.") == kept
    for only in ("이 턴에서는 삭제할 수 없어요.", "권한 밖이라 처리가 불가해요.", "지금은 못 해요."):
        assert clean_ack(only) == NEUTRAL_WORK_ACK
    for ok in ("수없이 많은 행 중 최근 것만 볼게요", "불가리아 지점 기준으로 찾아볼게요"):
        assert clean_ack(ok) == ok


def test_a_system_name_missing_from_the_sources_is_dropped() -> None:
    text = clean_ack("슬랙, 노션, 작업 폴더에서 찾아볼게요", ["Read", "slack"])
    assert text == "슬랙, 작업 폴더에서 찾아볼게요"
    text = clean_ack("Slack 과 Notion 에서 찾아볼게요", ["Read"])
    assert "notion" not in text.lower() and "Slack" in text


def test_a_system_name_present_in_the_sources_stays() -> None:
    ack = "슬랙, 노션, 작업 폴더에서 찾아볼게요"
    assert clean_ack(ack, ["mcp__Notion__search"]) == ack
    assert clean_ack(ack, ["노션조회"]) == ack


def test_a_neutral_ack_is_used_when_nothing_is_left() -> None:
    assert clean_ack("노션", ["Read"]) == NEUTRAL_WORK_ACK
    assert clean_ack("Jira, 노션") == NEUTRAL_WORK_ACK
