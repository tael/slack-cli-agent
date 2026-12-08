
from __future__ import annotations

from typing import Any

from review_support import assert_header_is_one_table, recorded

from slack_cli_agent.review.base import ReviewTarget
from slack_cli_agent.review.trace import DebugTraceTask


def make_task(**overrides) -> DebugTraceTask:
    kwargs: dict[str, Any] = {
        "ledger": None,
        "message_lookup": None,
        "transcript": None,
        "answer_finder": None,
        "reactions": None,
        "permalinks": None,
        "publisher": None,
        "engine": None,
        "troubleshoot_channel": "TS",
        "owner_only_channels": frozenset({"TS"}),
        "bot_display_name": "테스트봇",
        "code_dir": "/code",
        "persona_dir": "/persona",
        "owner_display_name": "관리자",
    }
    kwargs.update(overrides)
    return DebugTraceTask(**kwargs)


class TestClassVariables:
    def test_log_name_is_debug_trace(self) -> None:
        assert DebugTraceTask.log_name == "debug_trace"

    def test_does_not_retry_without_divider(self) -> None:
        assert make_task().retry_on_missing_split() is False


class TestPrompt:
    def test_requester_name_uses_injected_value_not_org_value(self) -> None:
        task = make_task(owner_display_name="관리자")
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        prompt = task.build_prompt(target, transcript="[대화록]", flagged="답변", question="")
        assert "관리자" in prompt
        assert "잘못됐다는 지적이 아니다" in prompt
        assert "테스트봇" in prompt

    def test_omits_the_clause_when_no_request_called_that_reply(self) -> None:
        task = make_task()
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        prompt = task.build_prompt(target, transcript="[대화록]", flagged="답변", question="")
        assert "그 답을 부른 요청" not in prompt


class TestHeader:
    def test_shows_requesting_human_and_target_response(self) -> None:
        task = make_task()
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        header = task.build_header(target, None, "https://slack/x")
        assert header.startswith("# 디버그 : 회의방\n")
        assert "| 요청한 사람 | <@U1> |" in header
        assert "https://slack/x" in header
        # The headers of the three reviews share one table shape.
        assert_header_is_one_table(header)

    def test_without_a_link_the_line_is_dropped(self) -> None:
        task = make_task()
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U1", channel_name="회의방", rich=True)
        header = task.build_header(target, None, "")
        assert "대상 답변" not in header


class _FakeMessageLookup:
    def __init__(self, msg) -> None:
        self._msg = msg

    def find(self, channel: str, ts: str):
        return self._msg


class _FakeTranscript:
    def transcript(self, channel: str, thread_ts: str) -> str:
        return "[대화록]"


class _FakeAnswerFinder:
    def find(self, channel: str, thread_ts: str, text: str, msg_ts: str | None = None):
        return None


class _FakeReactions:
    def mark_processing(self, channel: str, ts: str) -> None:
        pass

    def clear_processing(self, channel: str, ts: str) -> None:
        pass


class _FakePermalinks:
    def permalink(self, channel: str, ts: str) -> str:
        return f"https://slack.example/{channel}/{ts}"


class _FakePublisher:
    def __init__(self) -> None:
        self.posts: list = []

    def post(self, channel: str, thread_ts, text: str, *, rich: bool):
        self.posts.append((channel, thread_ts, text))
        return "parent.1" if thread_ts is None else None


class _FakeEngine:
    def __init__(self) -> None:
        self.calls: list = []

    def run(self, prompt: str, session_id: str | None, resume: bool, progress_log=None,
            request_id: str = "", requester: Any = None):
        from slack_cli_agent.engine.base import EngineResponse

        self.calls.append(prompt)
        return EngineResponse(
            ok=True,
            body="흐름 요약",
            session_id=session_id,
            model_actual=None,
            elapsed=0.0,
            turns=1,
            usage=None,
        )


class TestDuplicatePrevention:
    """Does not trace again for an answer that already got a trace.

    ReviewLedger + ReviewTask.run() already generalize this duplicate prevention, so
    DebugTraceTask only attaches to that structure with log_name="debug_trace"; no new
    storage layer.
    """

    def test_does_not_re_emit_answer_that_already_emitted_flow(self, database) -> None:
        from slack_cli_agent.review.ledger import ReviewLedger

        ledger = ReviewLedger(database)
        ledger.complete("debug_trace", "C1", "1.1", by="U1")
        engine = _FakeEngine()
        task = make_task(
            ledger=ledger,
            message_lookup=_FakeMessageLookup({"text": "답변", "ts": "1.1"}),
            transcript=_FakeTranscript(),
            answer_finder=_FakeAnswerFinder(),
            reactions=_FakeReactions(),
            permalinks=_FakePermalinks(),
            publisher=_FakePublisher(),
            engine=engine,
        )
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True)
        task.run(target)
        assert engine.calls == []

    def test_first_requested_flow_stays_in_ledger_as_done(self, database) -> None:
        from slack_cli_agent.review.ledger import ReviewLedger

        ledger = ReviewLedger(database)
        engine = _FakeEngine()
        task = make_task(
            ledger=ledger,
            message_lookup=_FakeMessageLookup({"text": "답변", "ts": "1.1"}),
            transcript=_FakeTranscript(),
            answer_finder=_FakeAnswerFinder(),
            reactions=_FakeReactions(),
            permalinks=_FakePermalinks(),
            publisher=_FakePublisher(),
            engine=engine,
        )
        target = ReviewTarget(channel="C1", ts="1.1", by_user="U2", channel_name="채널", rich=True)
        task.run(target)
        assert len(engine.calls) == 1
        rec = recorded(ledger, "debug_trace", "C1", "1.1")
        assert rec.status == "완료"
