"""Tests for review/records.py: clean_excerpt() and AnswerRecordFinder.

The finder keeps records of the same channel that have an answer, compares bodies
newest first, and falls back to the thread's last successful record. It reads the
audit DB table (kind='request').
"""

from __future__ import annotations

from slack_cli_agent.observability.audit import AuditLog
from slack_cli_agent.review.records import AnswerRecordFinder
from slack_cli_agent.slack.text import clean_excerpt


class TestBodyCleanup:
    def test_unescapes_entities_and_keeps_only_label_of_link(self) -> None:
        original_text = "&lt;안녕&gt; <https://x.com|라벨> <https://y.com>"
        assert clean_excerpt(original_text) == "안녕 라벨 https://y.com"

    def test_empty_string_stays_as_is(self) -> None:
        assert clean_excerpt("") == ""

    def test_none_stays_as_is(self) -> None:
        assert clean_excerpt(None) is None


class TestAnswerTranscriptLookup:
    def _finder(self, database, tmp_path) -> tuple[AnswerRecordFinder, AuditLog]:
        audit = AuditLog(database, tmp_path / "audit.jsonl")
        return AnswerRecordFinder(database), audit

    def test_finds_by_body_match(self, database, tmp_path) -> None:
        finder, audit = self._finder(database, tmp_path)
        audit.record_request(
            channel="C1", thread_ts="T1", message_ts="1.1", session_id="s1",
            resumed=False, model="m1", effort="low", elapsed=1.0, ok=True,
            answer="이것이 첫 번째 답변 본문이다",
        )
        audit.record_request(
            channel="C1", thread_ts="T1", message_ts="1.2", session_id="s1",
            resumed=False, model="m2", effort="high", elapsed=2.0, ok=True,
            answer="이것이 두 번째 답변 본문이다",
        )
        rec = finder.find("C1", "T1", "두 번째 답변 본문이다")
        assert rec is not None
        assert rec["model"] == "m2"

    def test_no_fallback_to_same_thread_record_if_body_and_clock_time_both_mismatch(self, database, tmp_path) -> None:
        """A preview mismatch must not fall back to the thread's last record, which would overwrite another answer's
        source message.
        """
        finder, audit = self._finder(database, tmp_path)
        audit.record_request(
            channel="C1", thread_ts="T1", message_ts="1.1", session_id="s1",
            resumed=False, model="m1", effort="low", elapsed=1.0, ok=True,
            answer="예전 답변",
        )
        assert finder.find("C1", "T1", "본문 안에 전혀 없는 글") is None

    def test_different_channel_is_not_found(self, database, tmp_path) -> None:
        finder, audit = self._finder(database, tmp_path)
        audit.record_request(
            channel="C2", thread_ts="T1", message_ts="1.1", session_id="s1",
            resumed=False, model="m1", effort="low", elapsed=1.0, ok=True,
            answer="다른 채널 답변",
        )
        assert finder.find("C1", "T1", "다른 채널 답변") is None

    def test_record_without_answer_field_dropped_from_target(self, database, tmp_path) -> None:
        finder, audit = self._finder(database, tmp_path)
        audit.record_request(
            channel="C1", thread_ts="T1", message_ts="1.1", session_id="s1",
            resumed=False, model="m1", effort="low", elapsed=1.0, ok=True,
        )
        assert finder.find("C1", "T1", "아무 글") is None

    def test_nothing_present_is_none(self, database, tmp_path) -> None:
        finder, _audit = self._finder(database, tmp_path)
        assert finder.find("C1", "T1", "글") is None


class TestAnswerTranscriptLookupOrdering:

    def _audit(self, database, tmp_path, clock):
        return AuditLog(database, tmp_path / "audit.jsonl", now=lambda: clock[0])

    def _rec(self, audit, *, thread_ts="T1", model="m1", answer="답", **extra):
        audit.record_request(
            channel="C1", thread_ts=thread_ts, message_ts="1.1", session_id="s1",
            resumed=False, model=model, effort="low", elapsed=1.0, ok=True,
            answer=answer, **extra,
        )

    def test_picks_the_record_with_same_post_ts_first(self, database, tmp_path) -> None:
        clock = [1000.0]
        audit = self._audit(database, tmp_path, clock)
        self._rec(audit, model="m1", answer="첫 답", answer_ts="1000.000100")
        self._rec(audit, model="m2", answer="둘째 답", answer_ts="1000.000200")
        rec = AnswerRecordFinder(database).find("C1", "T1", "알림 미리보기", msg_ts="1000.000100")
        assert rec is not None and rec["model"] == "m1"

    def test_both_sides_are_trimmed_the_same_way_and_compared(self, database, tmp_path) -> None:
        """Another answer written later is compared first. Polishing only the Slack side
        would make both that answer and the target fail to match, so the chosen record's
        model is checked too.
        """
        clock = [1000.0]
        audit = self._audit(database, tmp_path, clock)
        self._rec(audit, model="m1", answer="<@U0ACANBHY3U> **장애 보고** [대시보드](https://x.com) 링크를 확인했다")
        self._rec(audit, model="m2", answer="전혀 다른 나중 답변 본문이다")
        text = "<@U0ACANBHY3U> *장애 보고* <https://x.com|대시보드> 링크를 확인했다"
        rec = AnswerRecordFinder(database).find("C1", "T1", text)
        assert rec is not None and rec["model"] == "m1"

    def test_the_same_body_in_another_thread_is_not_picked(self, database, tmp_path) -> None:
        clock = [1000.0]
        audit = self._audit(database, tmp_path, clock)
        self._rec(audit, thread_ts="T2", answer="이것이 다른 스레드의 답변 본문이다")
        assert AnswerRecordFinder(database).find("C1", "T1", "이것이 다른 스레드의 답변 본문이다") is None

    def test_a_short_preview_is_not_used_for_body_comparison(self, database, tmp_path) -> None:
        clock = [1000.0]
        audit = self._audit(database, tmp_path, clock)
        self._rec(audit, answer="네 확인했습니다 이후 상세 본문")
        assert AnswerRecordFinder(database).find("C1", "T1", "네") is None

    def test_falls_back_to_record_with_close_post_clock_time_if_body_mismatches(self, database, tmp_path) -> None:
        clock = [1000.0]
        audit = self._audit(database, tmp_path, clock)
        self._rec(audit, model="m1", answer="예전 답")
        clock[0] = 2000.0
        self._rec(audit, model="m2", answer="최근 답")
        rec = AnswerRecordFinder(database).find("C1", "T1", "알림 미리보기 한 줄", msg_ts="998.5")
        assert rec is not None and rec["model"] == "m1"

    def test_does_not_back_off_when_far_from_post_time(self, database, tmp_path) -> None:
        clock = [1000.0]
        audit = self._audit(database, tmp_path, clock)
        self._rec(audit, answer="예전 답")
        assert AnswerRecordFinder(database).find("C1", "T1", "알림 미리보기 한 줄", msg_ts="500.0") is None


class TestAnswerTranscriptLookupReviewSupplement:

    def _audit(self, database, tmp_path, clock):
        return AuditLog(database, tmp_path / "audit.jsonl", now=lambda: clock[0])

    def _rec(self, audit, clock, at, *, thread_ts="T1", model="m1", answer="답", **extra):
        clock[0] = at
        audit.record_request(
            channel="C1", thread_ts=thread_ts, message_ts="1.1", session_id="s1",
            resumed=False, model=model, effort="low", elapsed=1.0, ok=True,
            answer=answer, **extra,
        )

    def test_other_reply_with_post_ts_is_not_picked_by_body_or_time(self, database, tmp_path) -> None:
        clock = [0.0]
        audit = self._audit(database, tmp_path, clock)
        self._rec(audit, clock, 1001.0, thread_ts="1000.000000", model="followup",
                  answer="루트 답변 본문 원래 내용과 같은 앞부분", answer_ts="1000.500000")
        rec = AnswerRecordFinder(database).find(
            "C1", "1000.000000", "루트 답변 본문 원래 내용과 같은 앞부분", msg_ts="1000.000000"
        )
        assert rec is None

    def test_a_record_written_long_after_the_message_is_not_chosen(self, database, tmp_path) -> None:
        clock = [0.0]
        audit = self._audit(database, tmp_path, clock)
        self._rec(audit, clock, 2040.5, thread_ts="T2", model="later", answer="나중에 올라간 다른 답")
        assert AnswerRecordFinder(database).find("C1", "T2", "알림 미리보기 한 줄", msg_ts="2000.0") is None

    def test_record_written_right_after_post_is_picked_by_time(self, database, tmp_path) -> None:
        clock = [0.0]
        audit = self._audit(database, tmp_path, clock)
        self._rec(audit, clock, 2001.5, thread_ts="T2", model="mine", answer="이 메시지의 답")
        rec = AnswerRecordFinder(database).find("C1", "T2", "알림 미리보기 한 줄", msg_ts="2000.0")
        assert rec is not None and rec["model"] == "mine"

    def test_dm_and_flat_answer_found_by_post_ts_even_if_threads_differ(self, database, tmp_path) -> None:
        """For an answer promoted to top level, the pointed message's thread_ts is its own
        ts, so it differs from the question thread.
        """
        clock = [0.0]
        audit = self._audit(database, tmp_path, clock)
        self._rec(audit, clock, 3001.0, thread_ts="2990.000000", model="dm",
                  answer="DM 답", answer_ts="3000.000000")
        rec = AnswerRecordFinder(database).find(
            "C1", "3000.000000", "알림 미리보기", msg_ts="3000.000000"
        )
        assert rec is not None and rec["model"] == "dm"

    def test_pointing_at_later_fragment_returns_response_record_and_fragment_display_mark(
        self, database, tmp_path
    ) -> None:
        clock = [0.0]
        audit = self._audit(database, tmp_path, clock)
        self._rec(audit, clock, 4002.0, model="long", answer="긴 답 전체 본문",
                  answer_ts="4000.000100", answer_parts=["4000.000100", "4000.000200"])
        rec = AnswerRecordFinder(database).find("C1", "T1", "뒤 조각 미리보기", msg_ts="4000.000200")
        assert rec is not None and rec["model"] == "long"
        assert rec["answer_parts"] == ["4000.000100", "4000.000200"]
