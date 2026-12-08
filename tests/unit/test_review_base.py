"""Tests for the shared ReviewTask flow in review/base.py."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from review_support import header_body_lines, recorded

from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.review.base import (
    ReviewTarget,
    ReviewTask,
    model_effort_cell,
    run_info_rows,
)
from slack_cli_agent.review.ledger import ReviewLedger


class FakeMessageLookup:
    def __init__(self, msg: Mapping[str, Any] | None) -> None:
        self._msg = msg

    def find(self, channel: str, ts: str) -> Mapping[str, Any] | None:
        return self._msg


class FakeTranscript:
    def transcript(self, channel: str, thread_ts: str) -> str:
        return f"[대화록:{channel}:{thread_ts}]"


class FakeAnswerFinder:
    def __init__(self, record: Mapping[str, Any] | None = None) -> None:
        self._record = record

    def find(self, channel: str, thread_ts: str, text: str, msg_ts: str | None = None) -> Mapping[str, Any] | None:
        return self._record


class FakeReactions:
    def __init__(self) -> None:
        self.processing: list[tuple[str, str]] = []
        self.cleared: list[tuple[str, str]] = []

    def mark_processing(self, channel: str, ts: str) -> None:
        self.processing.append((channel, ts))

    def clear_processing(self, channel: str, ts: str) -> None:
        self.cleared.append((channel, ts))


class FakePermalinks:
    def permalink(self, channel: str, ts: str) -> str:
        return f"https://slack.example/{channel}/{ts}"


class FakePublisher:
    def __init__(self) -> None:
        self.posts: list[tuple[str, str | None, str, bool]] = []
        self._next_ts = 1

    def post(self, channel: str, thread_ts: str | None, text: str, *, rich: bool) -> str | None:
        self.posts.append((channel, thread_ts, text, rich))
        ts = f"parent.{self._next_ts}"
        self._next_ts += 1
        return ts


class FakeEngine:
    def __init__(self, responses: list[EngineResponse]) -> None:
        self._responses = list(responses)
        # The real caller carries these; without them the slow report fails silently and tests still pass.
        self.model = "모델"
        self.effort = "medium"
        self.calls: list[tuple[str, str | None, bool]] = []
        self.progress_logs: list[Path | None] = []
        self.request_ids: list[str] = []
        self.requesters: list[Any] = []

    def run(
        self, prompt: str, session_id: str | None, resume: bool, progress_log: Path | None = None,
        request_id: str = "", requester: Any = None,
    ) -> EngineResponse:
        self.calls.append((prompt, session_id, resume))
        self.progress_logs.append(progress_log)
        self.request_ids.append(request_id)
        self.requesters.append(requester)
        return self._responses.pop(0)


class FakeAudit:
    def __init__(self, fail: bool = False) -> None:
        self.rows: list[tuple[str, dict[str, Any]]] = []
        self._fail = fail

    def record(self, kind: str, *, channel: str = "", thread_ts: str = "", **fields: Any) -> None:
        if self._fail:
            raise RuntimeError("기록 실패")
        self.rows.append((kind, {"channel": channel, "thread_ts": thread_ts, **fields}))


class FakeReviewProgress:
    """Stand-in for the progress port; the real one posts a Slack message and deletes it."""

    def __init__(self, log_path: Path | None = Path("/tmp/진행.log"), fail: bool = False) -> None:
        self._log_path = log_path
        self._fail = fail
        self.opened: list[tuple[str, str]] = []
        self.closed = 0

    @contextmanager
    def display(self, target: ReviewTarget, thread_ts: str) -> Iterator[Path | None]:
        if self._fail:
            raise RuntimeError("진행 표시를 열지 못했다")
        self.opened.append((target.channel, thread_ts))
        try:
            yield self._log_path
        finally:
            self.closed += 1


def _ok_response(body: str) -> EngineResponse:
    return EngineResponse(
        ok=True, body=body, session_id="s1", model_actual=None,
        elapsed=1.0, turns=1, usage=None,
    )


def _fail_response(body: str = "실패") -> EngineResponse:
    return EngineResponse(
        ok=False, body=body, session_id=None, model_actual=None,
        elapsed=1.0, turns=None, usage=None,
    )


class FakeReviewTask(ReviewTask):
    log_name = "fake_kind"
    emoji = "test"

    def build_prompt(self, target: ReviewTarget, *, transcript: str, flagged: str, question: str) -> str:
        return f"prompt:{flagged}"

    def header_title(self, target: ReviewTarget) -> str:
        return "head"

    def header_rows(
        self, target: ReviewTarget, record: Mapping[str, Any] | None, link: str
    ) -> list[tuple[str, str]]:
        return []


@dataclass
class Rig:
    ledger: ReviewLedger
    reactions: FakeReactions
    publisher: FakePublisher
    engine: FakeEngine
    message_lookup: FakeMessageLookup
    task: ReviewTask
    audit: FakeAudit


_MISSING = object()


def make_rig(database, *, msg=_MISSING, engine_responses=None, record=None, progress=None,
             audit=None, owner_only_channels=frozenset({"TS"}), slow_reporter=None,
             slots=None, slot_wait_sec=None, now=None) -> Rig:
    ledger = ReviewLedger(database, now)
    reactions = FakeReactions()
    publisher = FakePublisher()
    engine = FakeEngine(engine_responses or [_ok_response("요약===상세===상세내용")])
    message_lookup = FakeMessageLookup(
        {"thread_ts": "100.0", "text": "지목한 답변"} if msg is _MISSING else msg
    )
    audit = audit or FakeAudit()
    task = FakeReviewTask(
        ledger=ledger,
        message_lookup=message_lookup,
        transcript=FakeTranscript(),
        answer_finder=FakeAnswerFinder(record),
        reactions=reactions,
        permalinks=FakePermalinks(),
        publisher=publisher,
        engine=engine,
        troubleshoot_channel="TS",
        owner_only_channels=owner_only_channels,
        progress=progress,
        audit=audit,
        slow_reporter=slow_reporter,
        slots=slots,
        slot_wait_sec=slot_wait_sec,
    )
    return Rig(ledger, reactions, publisher, engine, message_lookup, task, audit)


class TestDuplicateRunPrevention:
    def test_already_completed_target_is_not_rerun(self, database) -> None:
        rig = make_rig(database)
        rig.ledger.complete("fake_kind", "C1", "1.1", by="U1")
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.calls == []


class FakeSlots:
    def __init__(self, size: int) -> None:
        self.free = size
        self.acquired: list[float | None] = []
        self.released = 0

    def acquire(self, timeout: float | None = None) -> object | None:
        self.acquired.append(timeout)
        if self.free <= 0:
            return None
        self.free -= 1
        return object()

    def release(self, token: object) -> None:
        self.released += 1
        self.free += 1


_target = ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True)


class TestConcurrentExecutionLimit:
    """A slot is waited for only after the ledger key is taken; rejected or repeat reactions never queue."""

    def test_target_already_acted_does_not_wait_for_slot(self, database) -> None:
        slots = FakeSlots(0)
        rig = make_rig(database, slots=slots, slot_wait_sec=900)
        rig.ledger.complete("fake_kind", "C1", "1.1", by="U1")
        rig.task.run(_target)
        assert slots.acquired == []

    def test_a_repeated_reaction_on_an_in_progress_target_does_not_wait_for_a_slot_either(self, database) -> None:
        slots = FakeSlots(0)
        rig = make_rig(database, slots=slots, slot_wait_sec=900)
        rig.ledger.begin("fake_kind", "C1", "1.1", by="U1")
        rig.task.run(_target)
        assert slots.acquired == []

    def test_a_disabled_check_does_not_wait_for_a_slot(self, database) -> None:
        slots = FakeSlots(0)
        rig = make_rig(database, slots=slots, owner_only_channels=frozenset())
        rig.task.run(_target)
        assert slots.acquired == []

    def test_restores_ledger_and_records_when_slot_not_obtained(self, database, caplog) -> None:
        slots = FakeSlots(0)
        rig = make_rig(database, slots=slots, slot_wait_sec=7)
        with caplog.at_level(logging.WARNING):
            rig.task.run(_target)
        assert slots.acquired == [7]
        assert rig.engine.calls == []
        assert rig.ledger.find("fake_kind", "C1", "1.1") is None
        assert "점검을 시작할 자리가 없다" in caplog.text

    def test_the_slot_is_returned_when_the_review_ends(self, database) -> None:
        slots = FakeSlots(1)
        rig = make_rig(database, slots=slots)
        rig.task.run(_target)
        assert len(rig.engine.calls) == 1
        assert (slots.free, slots.released) == (1, 1)

    def test_the_slot_is_returned_even_if_the_review_fails(self, database) -> None:
        class BrokenMessageLookup:
            def find(self, channel: str, ts: str) -> Mapping[str, Any] | None:
                raise RuntimeError("조회 중단")

        slots = FakeSlots(1)
        rig = make_rig(database, slots=slots)
        rig.task._message_lookup = BrokenMessageLookup()
        rig.task.run(_target)
        assert (slots.free, slots.released) == (1, 1)

    def test_stays_in_progress_during_execution_even_if_waiting_long_for_slot(self, database) -> None:
        """If slot waiting ate the ledger's run budget, a repeat reaction would start a second review."""
        clock = [0.0]

        class WaitingSlots(FakeSlots):
            def acquire(self, timeout: float | None = None) -> object | None:
                clock[0] += 900
                return super().acquire(timeout)

        rig = make_rig(database, slots=WaitingSlots(1), slot_wait_sec=900,
                       now=lambda: clock[0])
        seen: list[bool] = []
        inner = rig.engine.run

        def slow_run(*args: Any, **kwargs: Any) -> EngineResponse:
            clock[0] += 1000
            seen.append(rig.ledger.is_reviewed("fake_kind", "C1", "1.1"))
            return inner(*args, **kwargs)

        rig.engine.run = slow_run  # type: ignore[method-assign]
        rig.task.run(_target)
        assert seen == [True]

    def test_restores_ledger_and_notifies_even_if_slot_taking_raises_exception(self, database) -> None:
        class BrokenSlots(FakeSlots):
            def acquire(self, timeout: float | None = None) -> object | None:
                raise OSError("슬롯 디렉터리 쓰기 실패")

        slots = BrokenSlots(1)
        rig = make_rig(database, slots=slots, slot_wait_sec=7)
        rig.task.run(_target)
        assert rig.engine.calls == []
        assert rig.ledger.find("fake_kind", "C1", "1.1") is None
        assert any("슬롯 디렉터리 쓰기 실패" in str(p) for p in rig.publisher.posts)
        assert slots.released == 0


class TestNormalFlow:
    def test_posts_summary_and_detail_separately(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.publisher.posts) == 2
        parent_channel, parent_thread, parent_text, parent_rich = rig.publisher.posts[0]
        assert parent_channel == "TS"
        assert parent_thread is None
        assert "head" in parent_text and "요약" in parent_text
        assert parent_rich is True
        _detail_channel, detail_thread, detail_text, _ = rig.publisher.posts[1]
        assert detail_thread == "parent.1"
        assert detail_text == "상세내용"

    def test_the_person_who_reacted_is_passed_to_the_engine(self, database) -> None:
        """Without a requester the engine runs the review turn with owner privileges."""
        from slack_cli_agent.auth.principal import Principal, TrustLevel

        requester = Principal(user_id="U2", channel="C1", trust=TrustLevel.TRUSTED, is_direct_message=False)
        rig = make_rig(database)
        rig.task.run(ReviewTarget(
            channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True, requester=requester,
        ))
        assert rig.engine.requesters and set(rig.engine.requesters) == {requester}

    def test_leaves_done_record(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        rec = recorded(rig.ledger, "fake_kind", "C1", "1.1")
        assert rec.status == "완료"
        assert rec.by == "U2"

    def test_attaches_then_removes_in_progress_display(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.reactions.processing == [("C1", "1.1")]
        assert rig.reactions.cleared == [("C1", "1.1")]

    def test_posts_whole_as_summary_when_no_divider(self, database) -> None:
        rig = make_rig(database, engine_responses=[_ok_response("구분선없는본문")])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.publisher.posts) == 1
        assert "구분선없는본문" in rig.publisher.posts[0][2]


class TestWhenNoTarget:
    def test_if_the_message_is_not_found_it_quietly_gives_up(self, database) -> None:
        rig = make_rig(database, msg=None)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.calls == []
        assert rig.ledger.find("fake_kind", "C1", "1.1") is None


class TestModelCallFailure:
    def test_failure_deletes_record_and_posts_guidance(self, database) -> None:
        rig = make_rig(database, engine_responses=[_fail_response("엔진오류")])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.ledger.find("fake_kind", "C1", "1.1") is None
        assert len(rig.publisher.posts) == 1
        assert "엔진오류" in rig.publisher.posts[0][2]


class TestExceptionRaised:
    def test_an_exception_midway_clears_the_record(self, database) -> None:
        class BrokenMessageLookup:
            def find(self, channel: str, ts: str) -> Mapping[str, Any] | None:
                raise RuntimeError("조회 중단")

        rig = make_rig(database)
        rig.task._message_lookup = BrokenMessageLookup()
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.ledger.find("fake_kind", "C1", "1.1") is None
        assert len(rig.publisher.posts) == 1
        assert "중단" in rig.publisher.posts[0][2]


class TestTableAssemblyHelper:
    def test_model_effort_cell_shows_both_when_the_actual_model_differs(self) -> None:
        rec = {"model": "opus", "model_actual": "sonnet", "effort": "high"}
        assert model_effort_cell(rec) == "opus (실제 sonnet) / high"

    def test_model_effort_cell_is_a_question_mark_without_a_value(self) -> None:
        assert model_effort_cell(None) == "? / ?"

    def test_run_info_rows_says_not_found_without_a_record(self) -> None:
        assert run_info_rows(None) == [("실행 정보", "감사 기록에서 이 답변을 찾지 못해 뺐습니다")]

    def test_run_info_rows_writes_turn_count_together_with_elapsed(self) -> None:
        rows = run_info_rows({"model": "opus", "effort": "high", "elapsed": 12.3, "num_turns": 4})
        assert rows == [("모델 / effort", "opus / high"), ("소요", "12.3초, 4턴")]


def make_header_task(cls: type[ReviewTask]) -> ReviewTask:
    """build_header touches none of the collaborators, so they are left as None."""
    absence = cast(Any, None)
    return cls(
        ledger=absence, message_lookup=absence, transcript=absence, answer_finder=absence,
        reactions=absence, permalinks=absence, publisher=absence, engine=absence,
        troubleshoot_channel="TS",
    )


class TestHeaderAssembly:
    """A requester line outside the table split same-kind values between table and plain text."""

    def test_requester_row_goes_into_table(self) -> None:
        class check_with_row(FakeReviewTask):
            def header_rows(self, target, record, link):
                return [("대화", target.channel_name)]

        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        header = make_header_task(check_with_row).build_header(target, None, "")
        assert header_body_lines(header) == [
            "| 항목 | 값 |",
            "|---|---|",
            "| 대화 | 회의방 |",
            "| 요청한 사람 | <@U1> |",
        ]

    def test_a_label_may_differ_per_check_kind(self) -> None:
        class flagged_check(FakeReviewTask):
            requester_label = "지적한 사람"

        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        header = make_header_task(flagged_check).build_header(target, None, "")
        assert "| 지적한 사람 | <@U1> |" in header

    def test_the_title_is_top_level_and_a_divider_follows_the_table(self) -> None:
        """Body sections use `##`, so a `##` header title would read at the same level."""
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        header = make_header_task(FakeReviewTask).build_header(target, None, "")
        assert header.startswith("# ")
        assert not header.startswith("## ")
        assert header.rstrip().endswith("---")


class TestEmitsProgressSignalWhileCheckRuns:
    """Without a progress signal, a long review is indistinguishable from the bot not working."""

    def test_opens_progress_display_while_calling_engine(self, database) -> None:
        progress = FakeReviewProgress()
        rig = make_rig(database, progress=progress)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert progress.opened == [("C1", "100.0")]
        assert progress.closed == 1

    def test_the_log_path_decided_by_the_progress_display_is_passed_to_the_engine(self, database) -> None:
        """The tool hook writes this file and the display reads it; different paths freeze the display."""
        progress = FakeReviewProgress(log_path=Path("/tmp/특정.log"))
        rig = make_rig(database, progress=progress)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.progress_logs == [Path("/tmp/특정.log")]

    def test_without_progress_display_it_runs_as_is_without_a_log_path(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.progress_logs == [None]
        assert recorded(rig.ledger, "fake_kind", "C1", "1.1").status == "완료"

    def test_the_review_finishes_even_if_the_progress_display_fails(self, database) -> None:
        """The display is cosmetic; it must not abort the review."""
        rig = make_rig(database, progress=FakeReviewProgress(fail=True))
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert recorded(rig.ledger, "fake_kind", "C1", "1.1").status == "완료"


class retrying_task(FakeReviewTask):
    def retry_on_missing_split(self) -> bool:
        return True

    def missing_split_prompt(self) -> str:
        return "구분선을 넣어 다시 써라"


def _retry_rig(database, responses) -> Rig:
    rig = make_rig(database, engine_responses=responses)
    rig.task.__class__ = retrying_task
    return rig


class TestRetryAlsoPassesRequester:
    """The retry continues the same session, where a missing requester would open owner-level tools."""

    @staticmethod
    def _requester() -> Any:
        from slack_cli_agent.auth.principal import Principal, TrustLevel

        return Principal(user_id="U2", channel="C1", trust=TrustLevel.TRUSTED, is_direct_message=False)

    def test_passes_requester_to_divider_retry(self, database) -> None:
        requester = self._requester()
        rig = _retry_rig(database, [_ok_response("구분선없는본문"), _ok_response("요약===상세===상세내용")])
        rig.task.run(replace(_target, requester=requester))
        assert len(rig.engine.calls) == 2
        assert rig.engine.requesters == [requester, requester]

    def test_passes_the_requester_to_the_content_rewrite(self, database) -> None:
        requester = self._requester()
        rig = _content_check_rig(database, [_ok_response("요약===상세===끊김"), _ok_response("새요약===상세===이어짐")])
        rig.task.run(replace(_target, requester=requester))
        assert len(rig.engine.calls) == 2
        assert rig.engine.requesters == [requester, requester]


class TestPrePostFinalization:
    def test_finish_body_posts_corrected_body(self, database) -> None:
        """A real subclass uses this hook to write a correction elsewhere and drop it from the body."""
        rig = make_rig(database, record={"answer": "답"})
        received: list[Any] = []

        def finalization(target: ReviewTarget, body: str, record: Any) -> str:
            received.append((target.ts, body, record))
            return "고친요약===상세===고친상세"

        rig.task.finish_body = finalization  # type: ignore[method-assign]
        rig.task.run(_target)
        assert received == [("1.1", "요약===상세===상세내용", {"answer": "답"})]
        assert "고친요약" in rig.publisher.posts[0][2]
        assert rig.publisher.posts[1][2] == "고친상세"


class TestSessionIdDecidedByEngine:
    """The session ID format belongs to the CLI receiving the request, so the engine must choose it."""

    def test_the_review_does_not_build_session_ids_itself(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.calls[0][1] is None

    def test_retry_continues_session_that_first_pass_actually_used(self, database) -> None:
        """Without the engine-chosen ID the retry would land in a different conversation."""
        rig = _retry_rig(
            database,
            [
                EngineResponse(
                    ok=True, body="구분선없는본문", session_id="엔진이-정한-id",
                    model_actual=None, elapsed=1.0, turns=1, usage=None,
                ),
                _ok_response("요약===상세===상세내용"),
            ],
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        _, retry_session, continuation = rig.engine.calls[1]
        assert (retry_session, continuation) == ("엔진이-정한-id", True)

    def test_retry_uses_same_correlation_key_too(self, database) -> None:
        """One review calls the engine twice, so split keys would read as two reviews in aggregation."""
        rig = _retry_rig(
            database,
            [
                EngineResponse(
                    ok=True, body="구분선없는본문", session_id="엔진이-정한-id",
                    model_actual=None, elapsed=1.0, turns=1, usage=None,
                ),
                _ok_response("요약===상세===상세내용"),
            ],
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.request_ids[0]
        assert rig.engine.request_ids[0] == rig.engine.request_ids[1]

    def test_no_retry_when_primary_gives_no_session_id(self, database) -> None:
        """Resuming with nothing to resume would attach to another conversation or fail."""
        rig = _retry_rig(
            database,
            [
                EngineResponse(
                    ok=True, body="구분선없는본문", session_id=None,
                    model_actual=None, elapsed=1.0, turns=1, usage=None,
                ),
            ],
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.engine.calls) == 1
        assert "구분선없는본문" in rig.publisher.posts[0][2]


class TestCheckRunRecord:
    """A review spends minutes of engine time, and with no audit row there is no basis for a timeout."""

    def test_every_engine_call_records_duration_and_result(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        [(kind, fields)] = rig.audit.rows
        assert kind == "review"
        assert fields["review_kind"] == "fake_kind"
        assert fields["channel"] == "C1"
        assert fields["target_ts"] == "1.1"
        assert fields["elapsed"] == 1.0
        assert fields["ok"] is True
        assert fields["attempt"] == "main"

    def test_failed_call_is_also_kept_with_reason(self, database) -> None:
        response = EngineResponse(
            ok=False, body="시간 초과", session_id=None, model_actual=None,
            elapsed=900.0, turns=None, usage=None, failure_reason="timeout", engine="gemini",
        )
        rig = make_rig(database, engine_responses=[response])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        [(_, fields)] = rig.audit.rows
        assert fields["ok"] is False
        assert fields["failure"] == "timeout"
        assert fields["elapsed"] == 900.0
        assert fields["engine"] == "gemini"

    def test_check_ends_even_if_recording_fails(self, database) -> None:
        rig = make_rig(database, audit=FakeAudit(fail=True))
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert recorded(rig.ledger, "fake_kind", "C1", "1.1").status == "완료"

    def test_runs_without_recorder(self, database) -> None:
        rig = make_rig(database)
        rig.task._audit = None
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert recorded(rig.ledger, "fake_kind", "C1", "1.1").status == "완료"


class TestCheckReportAlsoOnlyToOwnerOnlyChannel:
    """A review report is model output built from the channel thread, so it crosses the same boundary."""

    def test_does_not_run_check_unless_owner_only(self, database) -> None:
        rig = make_rig(database, owner_only_channels=frozenset())
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.engine.calls == []
        assert rig.publisher.posts == []

    def test_does_not_leave_what_was_not_run_in_the_ledger_either(self, database) -> None:
        """A leftover in-progress row would block the retry even after the setting is fixed."""
        rig = make_rig(database, owner_only_channels=frozenset())
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert rig.ledger.find("fake_kind", "C1", "1.1") is None

    def test_runs_as_is_if_owner_only(self, database) -> None:
        rig = make_rig(database, owner_only_channels=frozenset({"TS"}))
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.engine.calls) == 1

    def test_turning_off_logs_the_reason(self, database, caplog) -> None:
        """Being switched off and never getting the reaction look the same without a logged reason."""
        with caplog.at_level(logging.WARNING):
            make_rig(database, owner_only_channels=frozenset())
        assert any("owner_only_channels" in r.getMessage() for r in caplog.records)


class FakeSlowReport:
    def __init__(self, fail: bool = False) -> None:
        self.metas: list[Any] = []
        self._fail = fail

    def maybe_report(self, meta: Any) -> str | None:
        if self._fail:
            raise RuntimeError("보고 실패")
        self.metas.append(meta)
        return "TS:1.0"


def _slow_rig(database, reporter, *, elapsed: float) -> Rig:
    response = replace(_ok_response("요약===상세===상세내용"), elapsed=elapsed)
    return make_rig(database, engine_responses=[response], slow_reporter=reporter)


class TestReportsWhenCheckIsSlow:
    """Without a slow report, a review running near the timeout leaves only one number in the audit."""

    def test_reports_when_baseline_is_exceeded(self, database) -> None:
        reporter = FakeSlowReport()
        _slow_rig(database, reporter, elapsed=900.0).task.run(
            ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True)
        )

        assert len(reporter.metas) == 1

    def test_the_report_carries_the_value_the_engine_ran(self, database) -> None:
        reporter = FakeSlowReport()
        _slow_rig(database, reporter, elapsed=900.0).task.run(
            ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True)
        )

        meta = reporter.metas[0]
        assert meta.elapsed_wall == 900.0
        assert meta.channel == "C1"
        assert meta.channel_name == "일반"
        # The flagged message text; without the input the delay cannot be read.
        assert meta.text == "지목한 답변"

    def test_baseline_verdict_is_made_by_reporter(self, database) -> None:
        """Filtering here too would put the threshold in two places that can drift apart."""
        reporter = FakeSlowReport()
        _slow_rig(database, reporter, elapsed=1.0).task.run(
            ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True)
        )

        assert len(reporter.metas) == 1

    def test_even_if_the_report_blows_up_the_check_result_goes_out(self, database) -> None:
        reporter = FakeSlowReport(fail=True)
        rig = _slow_rig(database, reporter, elapsed=900.0)

        rig.task.run(ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True))

        assert any("요약" in text for _, _, text, _ in rig.publisher.posts)

    def test_divider_retry_is_also_a_report_target(self, database) -> None:
        """The first call can be fast while the retry is slow, so skipping retries would hide that span."""
        reporter = FakeSlowReport()
        first = replace(_ok_response("구분선 없는 본문"), elapsed=1.0, session_id="S1")
        retry = replace(_ok_response("요약===상세===상세내용"), elapsed=900.0, session_id="S1")
        rig = make_rig(database, engine_responses=[first, retry], slow_reporter=reporter)
        rig.task.__class__ = retrying_task

        rig.task.run(ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True))

        assert [meta.elapsed_wall for meta in reporter.metas] == [1.0, 900.0]

    def test_retry_report_says_it_is_attached_session(self, database) -> None:
        reporter = FakeSlowReport()
        first = replace(_ok_response("구분선 없는 본문"), elapsed=1.0, session_id="S1")
        retry = replace(_ok_response("요약===상세===상세내용"), elapsed=900.0, session_id="S1")
        rig = make_rig(database, engine_responses=[first, retry], slow_reporter=reporter)
        rig.task.__class__ = retrying_task

        rig.task.run(ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True))

        assert [meta.resume for meta in reporter.metas] == [False, True]

    def test_it_checks_even_without_a_reporter(self, database) -> None:
        rig = make_rig(database)

        rig.task.run(ReviewTarget(channel="C1", ts="1.0", by_user="U1", channel_name="일반", rich=True))

        assert any("요약" in text for _, _, text, _ in rig.publisher.posts)


class TestCheckRecordModelColumn:
    """Putting the actual model in the model field made the requested model disappear from records."""

    def test_requested_model_goes_into_model_column(self, database) -> None:
        response = replace(_ok_response("요약===상세===상세"), model_asked="claude-opus-5")
        rig = make_rig(database, engine_responses=[response])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))

        [(_, fields)] = rig.audit.rows
        assert fields["model"] == "claude-opus-5"

    def test_actually_run_model_goes_in_separately(self, database) -> None:
        response = replace(
            _ok_response("요약===상세===상세"), model_asked="claude-opus-5",
            model_actual="claude-haiku-4-5",
        )
        rig = make_rig(database, engine_responses=[response])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))

        [(_, fields)] = rig.audit.rows
        assert fields["model"] == "claude-opus-5"
        assert fields["model_actual"] == "claude-haiku-4-5"

    def test_if_unknown_the_actual_column_is_not_put_in(self, database) -> None:
        response = replace(_ok_response("요약===상세===상세"), model_asked="claude-opus-5")
        rig = make_rig(database, engine_responses=[response])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))

        [(_, fields)] = rig.audit.rows
        assert "model_actual" not in fields


class content_check_task(FakeReviewTask):
    """Counts each break marker in the detail as one problem."""

    def content_problems(self, detail: str) -> list[str]:
        return [f"끊김 {detail.count('끊김')}건"] * min(detail.count("끊김"), 2)

    def content_retry_prompt(self, problems: list[str]) -> str:
        return "사슬을 이어 다시 써라 : " + "; ".join(problems)


def _content_check_rig(database, responses) -> Rig:
    rig = make_rig(database, engine_responses=responses)
    rig.task.__class__ = content_check_task
    return rig


class TestContentCheckAndSingleRewrite:
    """A mechanically detectable defect gets one rewrite; if it survives, a warning header and audit go out."""

    def test_pass_does_not_rewrite(self, database) -> None:
        rig = _content_check_rig(database, [_ok_response("요약===상세===이어짐")])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.engine.calls) == 1
        assert "점검을 통과하지 못했습니다" not in rig.publisher.posts[0][2]

    def test_a_cut_off_detail_is_rewritten_once_in_the_same_session(self, database) -> None:
        rig = _content_check_rig(
            database, [_ok_response("요약===상세===끊김"), _ok_response("새요약===상세===이어짐")]
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        prompt, session, resume = rig.engine.calls[1]
        assert prompt == "사슬을 이어 다시 써라 : 끊김 1건"
        assert (session, resume) == ("s1", True)
        assert len(rig.engine.calls) == 2
        summary_post, detail_post = rig.publisher.posts
        assert "새요약" in summary_post[2]
        assert "점검을 통과하지 못했습니다" not in summary_post[2]
        assert detail_post[2] == "이어짐"
        assert [f["attempt"] for k, f in rig.audit.rows if k == "review"] == ["main", "content_retry"]

    def test_if_it_remains_after_rewriting_a_warning_header_and_audit_record_are_left(self, database) -> None:
        rig = _content_check_rig(
            database, [_ok_response("요약===상세===끊김"), _ok_response("요약2===상세===끊김")]
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.engine.calls) == 2
        head = rig.publisher.posts[0][2]
        assert "점검을 통과하지 못했습니다.\n- 끊김 1건" in head
        # A rewrite that did not improve is not used.
        assert "요약2" not in head
        [(_, fields)] = [(k, f) for k, f in rig.audit.rows if k == "review_check_failed"]
        assert fields["review_kind"] == "fake_kind"
        assert fields["problems"] == ["끊김 1건"]
        assert recorded(rig.ledger, "fake_kind", "C1", "1.1").status == "완료"

    def test_a_worse_rewrite_posts_the_original_instead(self, database) -> None:
        rig = _content_check_rig(
            database, [_ok_response("원요약===상세===끊김"), _ok_response("요약2===상세===끊김끊김")]
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert "원요약" in rig.publisher.posts[0][2]
        assert rig.publisher.posts[1][2] == "끊김"

    def test_only_warns_without_rewrite_when_session_id_is_missing(self, database) -> None:
        rig = _content_check_rig(
            database,
            [EngineResponse(ok=True, body="요약===상세===끊김", session_id=None,
                            model_actual=None, elapsed=1.0, turns=1, usage=None)],
        )
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        assert len(rig.engine.calls) == 1
        assert "점검을 통과하지 못했습니다" in rig.publisher.posts[0][2]


_broken_5why = (
    "## 5 Why\n| 단계 | 물음 | 답 | 근거 |\n|---|---|---|---|\n"
    "| Why 1 | 왜 답변이 틀렸나 | 답변이 틀렸다 | 대화록 |\n"
    "| Why 2 | 왜 날씨가 흐렸나 | 구름이 많았다 | 미확인 |\n"
    "| Why 3 | 왜 구름이 많았나 | 습도가 높았다 | 미확인 |\n\n## 근본원인\n알 수 없다.\n"
)


class postmortem_check_task(FakeReviewTask):
    """Uses the real postmortem check rules and rejects a rewrite that dropped the section."""

    def content_problems(self, detail: str) -> list[str]:
        from slack_cli_agent.review.five_why import check_five_why

        return check_five_why(detail)

    def rewrite_rejected(self, rewrite: str, original: str) -> bool:
        from slack_cli_agent.review.five_why import five_why_dropped

        return five_why_dropped(rewrite, original)

    def content_retry_prompt(self, problems: list[str]) -> str:
        return "다시 써라"


class TestRewriteRemovesFiveWhySection:
    """A rewrite that drops or renames the `## 5 Why` section is rejected even with fewer problems."""

    def _run(self, database, rewrite_details: str) -> Rig:
        rig = make_rig(
            database,
            engine_responses=[
                _ok_response("원요약===상세===" + _broken_5why),
                _ok_response("새요약===상세===" + rewrite_details),
            ],
        )
        rig.task.__class__ = postmortem_check_task
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        return rig

    def _checks_source_uploaded(self, rig: Rig) -> None:
        from slack_cli_agent.review.five_why import check_five_why

        source_problem = check_five_why(_broken_5why)
        # The original needs more problems than the rewrite for the "fewer problems" path to apply.
        assert len(source_problem) >= 2
        summary_post, detail_post = rig.publisher.posts
        assert "원요약" in summary_post[2]
        assert "새요약" not in summary_post[2]
        assert detail_post[2] == _broken_5why.strip()
        assert "점검을 통과하지 못했습니다" in summary_post[2]
        assert "절이 없다" not in summary_post[2]
        failed = [f for k, f in rig.audit.rows if k == "review_check_failed"]
        assert [f["problems"] for f in failed] == [source_problem]

    def test_deleting_a_section_posts_the_source(self, database) -> None:
        self._checks_source_uploaded(self._run(database, "## 근본원인\n알 수 없다.\n"))

    def test_changing_a_section_title_posts_the_source(self, database) -> None:
        self._checks_source_uploaded(
            self._run(database, _broken_5why.replace("## 5 Why\n", "## 5 Why 분석\n", 1))
        )

    def test_keeping_only_the_title_and_deleting_the_table_posts_the_source(self, database) -> None:
        self._checks_source_uploaded(
            self._run(database, "## 5 Why\n원인을 특정하지 못했다.\n\n## 근본원인\n알 수 없다.\n")
        )

    def test_reducing_why_rows_uploads_source(self, database) -> None:
        two_rows = _broken_5why.replace("| Why 3 | 왜 구름이 많았나 | 습도가 높았다 | 미확인 |\n", "")
        self._checks_source_uploaded(self._run(database, two_rows))


class TestCheckRecordPerModelUsage:
    """Review records without usage dropped out of the per-model cost aggregation."""

    def test_leaves_usage_per_model_table_and_session(self, database) -> None:
        from slack_cli_agent.engine.base import ModelUsage, Usage
        response = EngineResponse(
            ok=True, body="요약===상세===상세내용", session_id="rs1", model_actual=None,
            elapsed=1.0, turns=1, usage=Usage(input_tokens=3, output_tokens=4),
            model_usage={"claude-opus-5-5": ModelUsage(output_tokens=4, cost_usd=0.5)},
        )
        rig = make_rig(database, engine_responses=[response])
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        [(kind, fields)] = rig.audit.rows
        assert kind == "review"
        assert fields["model_usage"]["claude-opus-5-5"]["cost_usd"] == 0.5
        assert fields["usage"]["output_tokens"] == 4
        assert fields["session_id"] == "rs1"

    def test_no_key_is_put_in_when_there_is_no_table(self, database) -> None:
        rig = make_rig(database)
        rig.task.run(ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True))
        [(_, fields)] = rig.audit.rows
        assert "model_usage" not in fields
