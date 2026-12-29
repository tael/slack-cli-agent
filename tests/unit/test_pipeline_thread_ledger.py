"""Thread ledger wiring in RequestPipeline."""

from __future__ import annotations

from typing import Any

from pipeline_builders import build_pipeline, make_ctx, ok_response
from pipeline_fakes import ReadViaTranscript
from pipeline_support import swap

from slack_cli_agent.session.manager import SessionDecision


class FakeLedger:
    def __init__(self, rendered: str = "", fail_append: bool = False) -> None:
        self.rendered = rendered
        self.fail_append = fail_append
        self.appended: list[dict[str, Any]] = []
        self.render_calls: list[tuple[str, str]] = []

    def append(self, channel, thread_ts, *, ts, asker, question, answer) -> None:
        if self.fail_append:
            raise OSError("disk full")
        self.appended.append(
            {"channel": channel, "thread_ts": thread_ts, "ts": ts, "asker": asker,
             "question": question, "answer": answer}
        )

    def render(self, channel, thread_ts, max_chars=6000) -> str:
        self.render_calls.append((channel, thread_ts))
        return self.rendered


class HistoryTranscript(ReadViaTranscript):
    """Wraps the shared fake so the history is not empty."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def thread_transcript(self, *args: Any, **kwargs: Any) -> str:
        self._inner.thread_transcript(*args, **kwargs)
        return "HISTORY"

    def with_history(self, transcript: str, current: Any) -> str:
        return self._inner.with_history(transcript, current)


def _build(ledger: FakeLedger, **kwargs: Any):
    pipeline, parts = build_pipeline(**kwargs)
    swap(pipeline, thread_ledger=ledger)
    swap(pipeline, transcript=HistoryTranscript(parts["transcript"]))
    return pipeline, parts


def test_question_and_answer_attach_to_ledger_after_success_turn() -> None:
    ledger = FakeLedger()
    pipeline, _ = _build(ledger, responses=[ok_response("답변입니다")])
    ctx = make_ctx(text="3번 질문")

    pipeline.handle(ctx)

    assert len(ledger.appended) == 1
    row = ledger.appended[0]
    assert (row["channel"], row["thread_ts"], row["ts"], row["asker"], row["question"]) == (
        ctx.channel, ctx.thread_ts, ctx.ts, ctx.user, "3번 질문",
    )
    assert "답변입니다" in row["answer"]


def test_ledger_comes_before_history_if_new_session() -> None:
    ledger = FakeLedger(rendered="LEDGER")
    pipeline, parts = _build(ledger, responses=[ok_response()])

    pipeline.handle(make_ctx())

    prompt = pipeline._prompt.build(
        make_ctx(), "thread", _decision(parts, resume=False),
    )
    assert prompt.index("LEDGER") < prompt.index("HISTORY")


def test_does_not_put_ledger_in_taken_over_session() -> None:
    ledger = FakeLedger(rendered="LEDGER")
    pipeline, parts = _build(ledger, responses=[ok_response()])

    prompt = pipeline._prompt.build(make_ctx(), "thread", _decision(parts, resume=True))

    assert "LEDGER" not in prompt
    assert ledger.render_calls == []


def test_empty_ledger_does_not_change_prompt() -> None:
    ledger = FakeLedger(rendered="")
    pipeline, parts = _build(ledger, responses=[ok_response()])

    prompt = pipeline._prompt.build(make_ctx(), "thread", _decision(parts, resume=False))

    assert prompt.startswith("HISTORY")


def test_channel_scope_does_not_get_an_ledger() -> None:
    ledger = FakeLedger(rendered="LEDGER")
    pipeline, parts = _build(ledger, responses=[ok_response()])

    prompt = pipeline._prompt.build(make_ctx(), "channel", _decision(parts, resume=False))

    assert "LEDGER" not in prompt


def test_answer_is_posted_even_if_ledger_record_fails() -> None:
    ledger = FakeLedger(fail_append=True)
    pipeline, parts = _build(ledger, responses=[ok_response("답변입니다")])

    outcome = pipeline.handle(make_ctx())

    assert outcome.ok is True
    assert parts["publisher"].posted


def _decision(parts: dict[str, Any], *, resume: bool) -> SessionDecision:
    return SessionDecision(
        session_id="s", resume=resume, rebuild_full=False, after_ts=None,
    )
