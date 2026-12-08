
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from slack_cli_agent.observability.response_archive import ResponseArchive

KST = timezone(timedelta(hours=9))


def _clock_at(stamp: datetime):
    return lambda: stamp


def test_record_records_in_the_same_form_as_the_source(tmp_path: Path) -> None:
    archive = ResponseArchive(tmp_path, clock=_clock_at(datetime(2026, 9, 14, 15, 30, tzinfo=KST)))

    path = archive.record(
        channel_slug="dm",
        user="U123",
        thread_ts="1700000000.000100",
        question="질문 내용",
        body="응답 내용",
        ok=True,
        elapsed_sec=12.3,
        turns=4,
    )

    assert path == tmp_path / "dm" / "2026-09-14.md"
    text = path.read_text()
    assert text == (
        "\n## 15:30 KST · 성공\n\n"
        "- 질문자 : U123\n"
        "- 스레드 : 1700000000.000100\n"
        "- 소요 : 12.3초, 4턴\n\n"
        "### 질문\n\n질문 내용\n\n"
        "### 응답\n\n응답 내용\n"
    )


def test_record_marks_a_failure_as_a_failure(tmp_path: Path) -> None:
    archive = ResponseArchive(tmp_path, clock=_clock_at(datetime(2026, 9, 14, 9, 5, tzinfo=KST)))

    path = archive.record(
        channel_slug="general",
        user="U999",
        thread_ts="1700000001.000200",
        question="q",
        body="b",
        ok=False,
        elapsed_sec=1.0,
        turns=None,
    )

    text = path.read_text()
    assert "· 실패" in text
    assert "- 소요 : 1.0초, 턴 정보 없음" in text
    assert "None" not in text


def test_record_appends_to_the_same_file_on_the_same_day(tmp_path: Path) -> None:
    archive = ResponseArchive(tmp_path, clock=_clock_at(datetime(2026, 9, 14, 10, 0, tzinfo=KST)))

    archive.record(
        channel_slug="dm", user="U1", thread_ts="1.1", question="첫번째", body="첫 응답",
        ok=True, elapsed_sec=1.0, turns=1,
    )
    archive.record(
        channel_slug="dm", user="U2", thread_ts="2.2", question="두번째", body="두 응답",
        ok=True, elapsed_sec=2.0, turns=2,
    )

    text = (tmp_path / "dm" / "2026-09-14.md").read_text()
    assert text.count("### 질문") == 2
    assert "첫번째" in text
    assert "두번째" in text


def test_read_day_returns_full_text_per_channel(tmp_path: Path) -> None:
    archive = ResponseArchive(tmp_path, clock=_clock_at(datetime(2026, 9, 14, 10, 0, tzinfo=KST)))
    archive.record(
        channel_slug="dm", user="U1", thread_ts="1.1", question="q1", body="b1",
        ok=True, elapsed_sec=1.0, turns=1,
    )
    archive.record(
        channel_slug="general", user="U2", thread_ts="2.2", question="q2", body="b2",
        ok=True, elapsed_sec=1.0, turns=1,
    )

    result = archive.read_day("2026-09-14").texts

    assert set(result) == {"dm", "general"}
    assert "q1" in result["dm"]
    assert "q2" in result["general"]


def test_read_day_gives_an_empty_mapping_when_the_directory_is_missing(tmp_path: Path) -> None:
    archive = ResponseArchive(tmp_path, clock=_clock_at(datetime(2026, 9, 14, 10, 0, tzinfo=KST)))

    assert archive.read_day("2026-09-14").texts == {}


def test_read_day_returns_an_empty_mapping_for_a_channel_without_that_days_file(tmp_path: Path) -> None:
    archive = ResponseArchive(tmp_path, clock=_clock_at(datetime(2026, 9, 14, 10, 0, tzinfo=KST)))
    archive.record(
        channel_slug="dm", user="U1", thread_ts="1.1", question="q1", body="b1",
        ok=True, elapsed_sec=1.0, turns=1,
    )

    assert archive.read_day("2026-09-15").texts == {}


def test_read_day_reads_the_rest_even_if_a_file_failed_reading(tmp_path: Path) -> None:
    archive = ResponseArchive(tmp_path, clock=_clock_at(datetime(2026, 9, 14, 10, 0, tzinfo=KST)))
    archive.record(
        channel_slug="dm", user="U1", thread_ts="1.1", question="q1", body="b1",
        ok=True, elapsed_sec=1.0, turns=1,
    )
    broken_dir = tmp_path / "broken" / "2026-09-14.md"
    broken_dir.mkdir(parents=True)

    result = archive.read_day("2026-09-14").texts

    assert "dm" in result
    assert "q1" in result["dm"]
    assert "broken" not in result


def test_thread_timestamps_extracts_without_duplicates_in_order_of_appearance() -> None:
    text = (
        "## 10:00 KST · 성공\n\n- 스레드 : 1700000000.000100\n\n"
        "## 10:05 KST · 성공\n\n- 스레드 : 1700000001.000200\n\n"
        "## 10:10 KST · 성공\n\n- 스레드 : 1700000000.000100\n"
    )

    result = ResponseArchive.thread_timestamps(text)

    assert result == ("1700000000.000100", "1700000001.000200")


def test_thread_timestamps_is_an_empty_tuple_without_a_thread_display_mark() -> None:
    assert ResponseArchive.thread_timestamps("아무 내용도 없다") == ()


def test_clock_has_no_default_value() -> None:
    with pytest.raises(TypeError):
        ResponseArchive(Path("/tmp/whatever"))  # type: ignore[call-arg]


def _archive(root: Path) -> ResponseArchive:
    return ResponseArchive(root, clock=_clock_at(datetime(2026, 9, 14, 10, 0, tzinfo=KST)))


def test_separately_reports_channel_with_read_failure(tmp_path: Path) -> None:
    """A skipped channel must be distinguishable from one with no records, or its retry state gets cleared."""
    archive = _archive(tmp_path)
    for name in ("공지", "잡담"):
        path = tmp_path / name / "2026-09-14.md"
        path.parent.mkdir(parents=True)
        path.write_text("본문")
    (tmp_path / "잡담" / "2026-09-14.md").chmod(0o000)
    try:
        assert archive.read_day("2026-09-14").unreadable == frozenset({"잡담"})
    finally:
        (tmp_path / "잡담" / "2026-09-14.md").chmod(0o644)


def test_empty_set_when_no_read_failure(tmp_path: Path) -> None:
    archive = _archive(tmp_path)
    path = tmp_path / "공지" / "2026-09-14.md"
    path.parent.mkdir(parents=True)
    path.write_text("본문")
    assert archive.read_day("2026-09-14").unreadable == frozenset()


def test_a_missing_directory_gives_an_empty_set(tmp_path: Path) -> None:
    assert _archive(tmp_path / "없음").read_day("2026-09-14").unreadable == frozenset()


def test_file_with_broken_encoding_also_counts_as_read_failure(tmp_path: Path) -> None:
    """Catching only OSError would let UnicodeDecodeError abort the batch."""
    archive = _archive(tmp_path)
    path = tmp_path / "잡담" / "2026-09-14.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe\x00\x81")
    read_state = archive.read_day("2026-09-14")
    assert read_state.unreadable == frozenset({"잡담"})
    assert read_state.texts == {}


def test_reads_once_and_returns_the_body_and_the_failure_together(tmp_path: Path) -> None:
    """Scanning twice could disagree if a file is repaired in between."""
    archive = _archive(tmp_path)
    path = tmp_path / "공지" / "2026-09-14.md"
    path.parent.mkdir(parents=True)
    path.write_text("본문")
    read_state = archive.read_day("2026-09-14")
    assert read_state.texts == {"공지": "본문"}
    assert read_state.unreadable == frozenset()
