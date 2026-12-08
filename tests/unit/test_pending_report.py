"""PendingReportStore keeps an unsent report and resends it.

Only the latest report is kept in a single file, and it is deleted only after a
successful send.
"""

from __future__ import annotations

import json
from pathlib import Path

from slack_cli_agent.reliability.pending_report import PendingReportStore


class TestPendingReportStore:
    def test_flush_does_nothing_when_there_is_no_report_to_save(self, tmp_path: Path) -> None:
        from slack_cli_agent.reliability.pending_report import PendingReportStore

        sent_thing: list[str] = []
        store = PendingReportStore(path=tmp_path / "pending_report.json", sender=sent_thing.append)

        store.flush()

        assert sent_thing == []

    def test_saving_leaves_json_in_the_file(self, tmp_path: Path) -> None:
        from slack_cli_agent.reliability.pending_report import PendingReportStore

        path = tmp_path / "pending_report.json"
        store = PendingReportStore(path=path, sender=lambda text: None)

        store.save("자동 재기동")

        stored_content = json.loads(path.read_text())
        assert stored_content["text"] == "자동 재기동"

    def test_the_save_clock_time_is_recorded_with_the_injected_clock(self, tmp_path: Path) -> None:
        from slack_cli_agent.reliability.pending_report import PendingReportStore

        path = tmp_path / "pending_report.json"
        store = PendingReportStore(path=path, sender=lambda text: None, now=lambda: 1234.5)

        store.save("사유")

        stored_content = json.loads(path.read_text())
        assert stored_content["at"] == 1234.5

    def test_makes_parent_directory_if_absent(self, tmp_path: Path) -> None:
        from slack_cli_agent.reliability.pending_report import PendingReportStore

        path = tmp_path / "없던" / "디렉터리" / "pending_report.json"
        store = PendingReportStore(path=path, sender=lambda text: None)

        store.save("사유")

        assert path.exists()

    def test_flush_success_sends_stored_phrase_and_deletes_file(self, tmp_path: Path) -> None:
        from slack_cli_agent.reliability.pending_report import PendingReportStore

        path = tmp_path / "pending_report.json"
        received_phrase: list[str] = []
        store = PendingReportStore(path=path, sender=received_phrase.append)
        store.save("자동 재기동 사유")

        store.flush()

        assert received_phrase == ["자동 재기동 사유"]
        assert not path.exists()

    def test_if_the_send_fails_the_stored_file_stays_as_is(self, tmp_path: Path) -> None:
        from slack_cli_agent.reliability.pending_report import PendingReportStore

        def always_failing(text: str) -> None:
            raise RuntimeError("슬랙에 아직 안 닿는다")

        path = tmp_path / "pending_report.json"
        store = PendingReportStore(path=path, sender=always_failing)
        store.save("자동 재기동 사유")

        store.flush()

        assert path.exists()
        stored_content = json.loads(path.read_text())
        assert stored_content["text"] == "자동 재기동 사유"

    def test_a_later_save_overwrites_an_earlier_save(self, tmp_path: Path) -> None:
        from slack_cli_agent.reliability.pending_report import PendingReportStore

        path = tmp_path / "pending_report.json"
        received_phrase: list[str] = []
        store = PendingReportStore(path=path, sender=received_phrase.append)
        store.save("첫 번째 사유")
        store.save("두 번째 사유")

        store.flush()

        assert received_phrase == ["두 번째 사유"]

    def test_second_flush_call_does_nothing(self, tmp_path: Path) -> None:
        from slack_cli_agent.reliability.pending_report import PendingReportStore

        path = tmp_path / "pending_report.json"
        received_phrase: list[str] = []
        store = PendingReportStore(path=path, sender=received_phrase.append)
        store.save("사유")

        store.flush()
        store.flush()

        assert received_phrase == ["사유"]

    def test_a_saved_file_with_broken_json_is_skipped_without_raising(self, tmp_path: Path) -> None:
        from slack_cli_agent.reliability.pending_report import PendingReportStore

        path = tmp_path / "pending_report.json"
        path.write_text("{ 이것은 JSON 이 아니다")
        received_phrase: list[str] = []
        store = PendingReportStore(path=path, sender=received_phrase.append)

        store.flush()

        assert received_phrase == []


class TestTwoProcessesDoNotSendSimultaneously:
    """Ingress and worker read the same file. If both sent the same report, a duplicate DM goes out; and clearing a
    report saved while the other side was sending would lose it.
    """

    def test_only_the_side_picked_first_is_sent(self, tmp_path: Path) -> None:
        path = tmp_path / "pending.json"
        sent_item: list[str] = []

        def other_also_sees_while_sending(text: str) -> None:
            sent_item.append(text)
            PendingReportStore(path=path, sender=sent_item.append).flush()

        PendingReportStore(path=path, sender=lambda _t: None).save("장애 보고")
        PendingReportStore(path=path, sender=other_also_sees_while_sending).flush()

        assert sent_item == ["장애 보고"]

    def test_a_report_stored_during_the_send_remains(self, tmp_path: Path) -> None:
        path = tmp_path / "pending.json"
        store = PendingReportStore(path=path, sender=lambda text: store.save("발송 중에 생긴 보고"))
        store.save("먼저 있던 보고")

        store.flush()

        assert path.exists()
        assert "발송 중에 생긴 보고" in path.read_text(encoding="utf-8")

    def test_on_send_failure_it_is_put_back_and_leaves_the_next_chance(self, tmp_path: Path) -> None:
        path = tmp_path / "pending.json"

        def failure(text: str) -> None:
            raise RuntimeError("슬랙에 못 닿는다")

        store = PendingReportStore(path=path, sender=failure)
        store.save("장애 보고")

        store.flush()

        assert path.exists()
        sent_item: list[str] = []
        PendingReportStore(path=path, sender=sent_item.append).flush()
        assert sent_item == ["장애 보고"]
