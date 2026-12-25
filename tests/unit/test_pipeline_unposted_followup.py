"""An answer nobody saw leaves the thread's watches and awaiting state as they were."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pipeline_builders import (
    FakeAwaiting,
    FakePublisher,
    FakeQuestionLiveness,
    FakeWatchQueue,
    build_pipeline,
    make_ctx,
    ok_response,
)

from slack_cli_agent.guard.watch import WatchPromiseGuard
from slack_cli_agent.slack.publisher import PostReceipt

_CLOSING = "종결.\n\n모두 반영됐습니다."


class _PostFails(FakePublisher):
    def post_receipt(
        self, channel: str, thread_ts: str, text: str, rich: bool, *, flat: bool = False,
    ) -> PostReceipt | None:
        raise RuntimeError("slack down")


def _run(tmp_path: Path, body: str, **kwargs: Any) -> tuple[FakeWatchQueue, FakeAwaiting]:
    queue, awaiting = FakeWatchQueue(), FakeAwaiting()
    pipeline, _deps = build_pipeline(
        responses=[ok_response(body=body)], guards=[WatchPromiseGuard()],
        watch_queue=queue, awaiting=awaiting, tmp_path=tmp_path, **kwargs,
    )
    pipeline.handle(make_ctx())
    return queue, awaiting


def test_a_closing_reply_that_failed_to_post_keeps_the_watches_open(tmp_path: Path) -> None:
    queue, awaiting = _run(tmp_path, _CLOSING, publisher=_PostFails())

    assert queue.closed == []
    assert awaiting.calls == []


def test_a_closing_reply_that_posted_closes_the_thread(tmp_path: Path) -> None:
    queue, awaiting = _run(tmp_path, _CLOSING)

    assert len(queue.closed) == 1
    assert awaiting.calls[-1][2] is False


def test_a_question_that_failed_to_post_is_not_awaited(tmp_path: Path) -> None:
    _queue, awaiting = _run(tmp_path, "어느 쪽으로 할까요?\n[[ASK]]", publisher=_PostFails())

    assert not any(waiting for *_, waiting in awaiting.calls)


def test_a_question_that_posted_is_awaited(tmp_path: Path) -> None:
    _queue, awaiting = _run(tmp_path, "어느 쪽으로 할까요?\n[[ASK]]")

    assert awaiting.calls[-1][2] is True


def test_a_closing_reply_withheld_for_a_deleted_question_keeps_the_watches_open(tmp_path: Path) -> None:
    queue, awaiting = _run(tmp_path, _CLOSING, origin_alive=FakeQuestionLiveness(False))

    assert queue.closed == []
    assert awaiting.calls == []


def test_a_question_withheld_for_a_deleted_question_is_not_awaited(tmp_path: Path) -> None:
    _queue, awaiting = _run(tmp_path, "어느 쪽?\n[[ASK]]", origin_alive=FakeQuestionLiveness(False))

    assert not any(waiting for *_, waiting in awaiting.calls)


def _launch_trace(tmp_path: Path, run_id: str) -> None:
    slot = tmp_path / ".watch-out"
    slot.mkdir(exist_ok=True)
    (slot / f"{run_id}.out").write_text("", encoding="utf-8")


def test_launched_work_is_watched_even_when_the_post_failed(tmp_path: Path) -> None:
    _launch_trace(tmp_path, "고정아이디")

    queue, _awaiting = _run(tmp_path, "띄웠습니다", publisher=_PostFails(), new_run_id=lambda: "고정아이디")

    assert len(queue.enqueued) == 1


def test_launched_work_is_watched_even_when_the_question_was_deleted(tmp_path: Path) -> None:
    _launch_trace(tmp_path, "고정아이디")

    queue, _awaiting = _run(
        tmp_path, "띄웠습니다", origin_alive=FakeQuestionLiveness(False), new_run_id=lambda: "고정아이디",
    )

    assert len(queue.enqueued) == 1


def test_a_tag_watch_is_not_registered_for_an_unposted_reply(tmp_path: Path) -> None:
    queue, _awaiting = _run(tmp_path, "네\n\n[[WATCH: 작업 상태]]", publisher=_PostFails())

    assert queue.enqueued == []
