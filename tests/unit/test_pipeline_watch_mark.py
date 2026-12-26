"""Watch mark cleanup around watch replacement and thread closing."""

from __future__ import annotations

from pathlib import Path

from pipeline_builders import FakeWatchQueue, build_pipeline, make_ctx, ok_response
from pipeline_fakes import FakeReactions

from slack_cli_agent.guard.watch import WatchPromiseGuard
from slack_cli_agent.reliability.watchjobs import WatchJobQueue
from slack_cli_agent.storage.database import Database


class MarkReactions(FakeReactions):
    def clear_watch(self, channel: str, ts: str) -> bool:
        self.events.append(("clear_watch", channel, ts))
        return True


class OpenWatchQueue(FakeWatchQueue):
    """Reports watches that were open before the enqueue."""

    def __init__(self, open_before: list[str], *, replaced: bool) -> None:
        super().__init__()
        self._open_before = open_before
        self._replaced = replaced

    def open_msg_ts(self, channel: str, thread_ts: str) -> list[str]:
        return list(self._open_before)

    def active_watch(self, channel: str, msg_ts: str) -> bool:
        return not self._replaced and msg_ts in self._open_before


def _run(queue: FakeWatchQueue, body: str, tmp_path: Path) -> list[tuple[str, str, str]]:
    reactions = MarkReactions()
    pipeline, _deps = build_pipeline(
        responses=[ok_response(body=body)], guards=[WatchPromiseGuard()],
        watch_queue=queue, reactions=reactions, tmp_path=tmp_path,
    )
    pipeline.handle(make_ctx())
    return reactions.events


def test_replaced_earlier_watch_loses_its_watch_mark(tmp_path: Path) -> None:
    queue = OpenWatchQueue(["1700000000.000050"], replaced=True)

    events = _run(queue, "네\n\n[[WATCH: 작업 상태]]", tmp_path)

    assert ("done", "C1", "1700000000.000050") in events


def test_still_open_earlier_watch_keeps_its_mark(tmp_path: Path) -> None:
    queue = OpenWatchQueue(["1700000000.000050"], replaced=False)

    events = _run(queue, "네\n\n[[WATCH: 작업 상태]]", tmp_path)

    assert ("done", "C1", "1700000000.000050") not in events


def test_closing_the_thread_clears_the_watch_mark_on_the_root(tmp_path: Path) -> None:
    events = _run(FakeWatchQueue(), "종결.\n\n모두 반영됐습니다.", tmp_path)

    assert ("clear_watch", "C1", "1700000001.000100") in events


def _registered_msg_ts(tmp_path: Path, **ctx_overrides: object) -> str:
    queue = FakeWatchQueue()
    pipeline, _deps = build_pipeline(
        responses=[ok_response(body="네\n\n[[WATCH: 작업 상태]]")], guards=[WatchPromiseGuard()],
        watch_queue=queue, reactions=MarkReactions(), tmp_path=tmp_path,
    )
    pipeline.handle(make_ctx(**ctx_overrides))
    return queue.enqueued[0]["msg_ts"]


def test_a_watch_registered_by_a_resume_step_marks_the_origin_message(tmp_path: Path) -> None:
    step = {"n": 1, "origin_ts": "1700000000.000010", "origin_start": 1.0}

    msg_ts = _registered_msg_ts(tmp_path, ts="1700000000.000010.r1", extra={"auto_resume": step})

    assert msg_ts == "1700000000.000010"


def test_a_watch_registered_by_a_watch_followup_has_no_message_to_mark(tmp_path: Path) -> None:
    assert _registered_msg_ts(tmp_path, extra={"watch_followup": True}) == ""


def test_a_watch_keeps_the_bot_id_of_the_sender(tmp_path: Path) -> None:
    queue = FakeWatchQueue()
    pipeline, _deps = build_pipeline(
        responses=[ok_response(body="네\n\n[[WATCH: 작업 상태]]")], guards=[WatchPromiseGuard()],
        watch_queue=queue, reactions=MarkReactions(), tmp_path=tmp_path,
    )
    pipeline.handle(make_ctx(bot_id="BPEER"))
    assert queue.enqueued[0]["extra"]["bot_id"] == "BPEER"


def test_failed_registration_keeps_the_earlier_watch_and_its_mark(database: Database, tmp_path: Path) -> None:
    queue = WatchJobQueue(database)
    ctx = make_ctx()
    queue.enqueue(ctx.channel, ctx.thread_ts, "daily_settlement_dag 확인", msg_ts="1700000000.000050")
    database.connect().execute(
        "CREATE TRIGGER reject_watch_insert BEFORE INSERT ON watch_jobs "
        "BEGIN SELECT RAISE(ABORT, 'insert rejected'); END"
    )
    reactions = MarkReactions()
    pipeline, _deps = build_pipeline(
        responses=[ok_response(body="네\n\n[[WATCH: daily_settlement_dag 확인]]")], guards=[WatchPromiseGuard()],
        watch_queue=queue, reactions=reactions, tmp_path=tmp_path,
    )

    pipeline.handle(ctx)

    assert queue.active_watch(ctx.channel, "1700000000.000050")
    assert ("done", ctx.channel, "1700000000.000050") not in reactions.events
