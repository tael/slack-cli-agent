"""IntakeAck sharing a request's first ack with the ingress process through claim files."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from slack_cli_agent.core.ack_claims import HAIKU_OWNER, AckClaims, RequestClaim
from slack_cli_agent.core.intake_ack import AckOutcome, IntakeAck

MAIN_ACK = "메인 문장이에요"


def _request(tmp_path: Path) -> RequestClaim:
    return AckClaims(tmp_path / "claims").for_request("C1", "100.5")


def _transcript(tmp_path: Path) -> Path:
    return tmp_path / "t.jsonl"


def _say(tmp_path: Path) -> None:
    row = {
        "type": "assistant", "timestamp": datetime.now(UTC).isoformat(),
        "message": {"content": [{"type": "text", "text": f"ACK: {MAIN_ACK}"}], "stop_reason": "tool_use"},
    }
    _transcript(tmp_path).write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")


class Poster:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def __call__(self, text: str) -> str:
        self.texts.append(text)
        return "200.1"


def _ack(tmp_path: Path, poster: Poster, claim: RequestClaim | None, **kwargs: Any) -> IntakeAck:
    return IntakeAck(
        transcript=lambda: _transcript(tmp_path), read_main=True, post=poster,
        after_sec=0.0, start=time.time(), poll_sec=0.01,
        claims=claim, origin_at=100.5, **kwargs,
    )


def _wait_for(condition: Callable[[], object], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def _haiku_posted(request: RequestClaim, ts: str = "150.2") -> None:
    assert request.claim(HAIKU_OWNER)
    request.record_posted(owner=HAIKU_OWNER, source="haiku", posted_at=time.time(), message_ts=[ts])


class TestHaikuAlreadyPosted:
    def test_the_main_ack_is_not_posted_and_the_haiku_post_is_adopted(self, tmp_path: Path) -> None:
        request, poster = _request(tmp_path), Poster()
        _haiku_posted(request)
        with _ack(tmp_path, poster, request) as ack:
            _say(tmp_path)
            time.sleep(0.1)
        assert poster.texts == []
        assert ack.outcome.posted and ack.outcome.source == "haiku"
        assert ack.posted_ts == ("150.2",)

    def test_audit_fields_omit_the_start_based_latency_and_keep_the_user_one(self, tmp_path: Path) -> None:
        request = _request(tmp_path)
        _haiku_posted(request)
        with _ack(tmp_path, Poster(), request) as ack:
            pass
        fields = ack.outcome.audit_fields()
        assert "ack_latency_sec" not in fields
        assert fields["ack_source"] == "haiku" and fields["ack_user_latency_sec"] > 0

    def test_retract_deletes_the_adopted_message(self, tmp_path: Path) -> None:
        request = _request(tmp_path)
        _haiku_posted(request)
        deleted: list[str] = []
        with _ack(tmp_path, Poster(), request) as ack:
            pass
        assert ack.retract(deleted.append) == 1 and deleted == ["150.2"]


class TestHaikuLate:
    def test_the_watcher_posts_and_the_late_haiku_claim_fails(self, tmp_path: Path) -> None:
        request, poster = _request(tmp_path), Poster()
        with _ack(tmp_path, poster, request) as ack:
            _say(tmp_path)
            _wait_for(lambda: ack._posted is not None)
        assert poster.texts == [MAIN_ACK]
        assert request.claim(HAIKU_OWNER) is False
        assert request.read()["source"] == "main"
        assert ack.outcome.user_latency_sec is not None

    def test_a_claim_in_flight_is_adopted_after_the_claimant_writes_its_record(self, tmp_path: Path) -> None:
        request, poster = _request(tmp_path), Poster()
        assert request.claim(HAIKU_OWNER)
        with _ack(tmp_path, poster, request) as ack:
            _say(tmp_path)
            time.sleep(0.1)
            request.record_posted(owner=HAIKU_OWNER, source="haiku", posted_at=time.time(), message_ts=["7.7"])
            _wait_for(lambda: ack._posted is not None)
        assert poster.texts == [] and ack.posted_ts == ("7.7",)

    def test_a_failed_claimant_leaves_the_request_without_an_ack(self, tmp_path: Path) -> None:
        request, poster = _request(tmp_path), Poster()
        assert request.claim(HAIKU_OWNER)
        request.record_failed(owner=HAIKU_OWNER, reason="post_failed")
        with _ack(tmp_path, poster, request) as ack:
            _say(tmp_path)
            _wait_for(lambda: ack._posted is not None)
        assert poster.texts == [] and not ack.outcome.posted
        assert ack.outcome.reason == "claimed_without_post"


class TestAnswerEndsFirst:
    def test_ending_without_an_ack_closes_the_claim_against_a_late_haiku(self, tmp_path: Path) -> None:
        request, poster = _request(tmp_path), Poster()
        with _ack(tmp_path, poster, request) as ack:
            pass
        assert not ack.outcome.posted
        assert request.read()["state"] == "closed"
        assert request.claim(HAIKU_OWNER) is False

    def test_ending_while_the_claimant_is_mid_post_adopts_its_record(self, tmp_path: Path) -> None:
        request = _request(tmp_path)
        assert request.claim(HAIKU_OWNER)
        ack = _ack(tmp_path, Poster(), request)
        with ack:
            request.record_posted(owner=HAIKU_OWNER, source="haiku", posted_at=time.time(), message_ts=["8.8"])
        assert ack.outcome.posted and ack.posted_ts == ("8.8",)


class TestWithoutClaims:
    def test_behaves_as_before_and_adds_no_user_latency_without_origin(self, tmp_path: Path) -> None:
        poster = Poster()
        ack = IntakeAck(
            transcript=lambda: _transcript(tmp_path), read_main=True, post=poster,
        after_sec=0.0, start=time.time(), poll_sec=0.01,
        )
        with ack:
            _say(tmp_path)
            _wait_for(lambda: ack._posted is not None)
        assert poster.texts == [MAIN_ACK]
        assert "ack_user_latency_sec" not in ack.outcome.audit_fields()
        assert "ack_latency_sec" in ack.outcome.audit_fields()


def test_outcome_fields_of_a_non_haiku_source_keep_both_latencies() -> None:
    outcome = AckOutcome(posted=True, latency_sec=1.5, source="main", user_latency_sec=4.0)
    assert outcome.audit_fields() == {
        "ack_posted": True, "ack_latency_sec": 1.5, "ack_user_latency_sec": 4.0, "ack_source": "main",
    }


class TestWorkerPipeline:
    def _run(self, tmp_path: Path, *, haiku_posted: bool, after_sec: float = 0.0) -> Any:
        from pipeline_support import let_delegate, swap
        from test_pipeline import build_pipeline, make_ctx, ok_response

        pipeline, deps = build_pipeline(responses=[ok_response()], tmp_path=tmp_path)
        claims = AckClaims(tmp_path / "claims")
        ctx = make_ctx(
            user="UOWNER", text="다음 주 일정을 정리해줘", ts="1700000001.000100", thread_ts="1700000001.000100",
        )
        if haiku_posted:
            _haiku_posted(claims.for_request(ctx.channel, ctx.ts), ts="150.2")
        swap(pipeline, plan_gate_responses=3)
        let_delegate(pipeline)
        pipeline._intake_ack = True
        pipeline._intake_ack_after_sec = after_sec
        pipeline._intake_ack_poll_sec = 0.01
        pipeline._transcript_file = lambda *_a: _transcript(tmp_path)
        pipeline._ack_claims = claims
        pipeline.handle(ctx)
        return deps

    def test_a_haiku_ack_means_no_second_post_and_the_row_names_it(self, tmp_path: Path) -> None:
        deps = self._run(tmp_path, haiku_posted=True)
        assert [p["text"] for p in deps["publisher"].posted] == ["답변입니다"]
        row = deps["audit"].records[0]
        assert row["ack_posted"] is True and row["ack_source"] == "haiku"
        assert "ack_latency_sec" not in row and row["ack_user_latency_sec"] > 0

    def test_an_answer_that_beats_every_ack_closes_the_claim_against_a_late_haiku(self, tmp_path: Path) -> None:
        deps = self._run(tmp_path, haiku_posted=False, after_sec=60.0)
        assert [p["text"] for p in deps["publisher"].posted] == ["답변입니다"]
        assert deps["audit"].records[0]["ack_posted"] is False
        late = AckClaims(tmp_path / "claims").for_request("C1", "1700000001.000100")
        assert late.read()["state"] == "closed" and late.claim(HAIKU_OWNER) is False
