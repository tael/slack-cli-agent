"""open_msg_ts must reflect watches closed by a later enqueue in the same thread."""

from __future__ import annotations

from slack_cli_agent.reliability.watchjobs import WatchJobQueue


def test_folded_earlier_watch_is_no_longer_open_after_enqueue(database) -> None:
    queue = WatchJobQueue(database, now=lambda: 1000.0)
    queue.enqueue("C1", "T1", "배포 결과 확인", msg_ts="1.1")
    assert queue.open_msg_ts("C1", "T1") == ["1.1"]

    queue.enqueue("C1", "T1", "알림 도착 확인", msg_ts="1.2")

    assert queue.open_msg_ts("C1", "T1") == ["1.2"]
    assert not queue.active_watch("C1", "1.1")
