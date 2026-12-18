"""Transcript reader for the Antigravity CLI (gemini).

The record format is an undocumented CLI internal. The values pinned here may break
when the CLI version changes; these tests exist to make that breakage observable.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from slack_cli_agent.engine.transcript import GeminiTranscriptReader

USER_STEP = 14
MODEL_STEP = 15
TOOL_STEP = 132


def varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def metadata_with_ts(ts: int) -> bytes:
    """Same shape as the real file: field 1 is a protobuf Timestamp submessage."""
    inner = b"\x08" + varint(ts)
    return b"\x0a" + varint(len(inner)) + inner


def metadata_with_precise_ts(seconds: int, nanos: int) -> bytes:
    inner = b"\x08" + varint(seconds) + b"\x10" + varint(nanos)
    return b"\x0a" + varint(len(inner)) + inner


def field(number: int, body: bytes) -> bytes:
    return varint(number << 3 | 2) + varint(len(body)) + body


def tool_payload(call_id: str, tool: str) -> bytes:
    """Nesting as in the real file: step_payload 5 -> 4 holds the call id (1) and name (2)."""
    call = field(1, call_id.encode()) + field(2, tool.encode())
    return field(5, field(1, b"\x08\x01") + field(4, call))


def write_db(root: Path, session_id: str, rows: list[tuple[int, int, bytes, bytes]]) -> Path:
    conversations = root / ".gemini" / "antigravity-cli" / "conversations"
    conversations.mkdir(parents=True, exist_ok=True)
    path = conversations / f"{session_id}.db"
    con = sqlite3.connect(path)
    con.execute(
        "create table steps (`idx` integer, `step_type` integer, `status` integer,"
        " `metadata` blob, `step_payload` blob, primary key (`idx`))"
    )
    con.executemany("insert into steps (`idx`,`step_type`,`metadata`,`step_payload`) values (?,?,?,?)", rows)
    con.commit()
    con.close()
    return path


class TestReadsGeminiTranscript:
    def test_emits_a_clock_time_per_step(self, tmp_path: Path) -> None:
        write_db(tmp_path, "S1", [
            (0, USER_STEP, metadata_with_ts(1789754523), b""),
            (1, MODEL_STEP, metadata_with_ts(1789754530), b""),
        ])
        events = GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1")

        assert [event.ts for event in events] == [1789754523.0, 1789754530.0]

    def test_reads_down_to_sub_second_digits(self) -> None:
        """Truncating to seconds makes the span sum exceed the total span, pushing a share past 100 percent."""
        from slack_cli_agent.engine.gemini_proto import _gemini_step_ts

        assert _gemini_step_ts(metadata_with_precise_ts(1789754523, 140929000)) == 1789754523.140929

    def test_writes_only_seconds_if_there_are_no_nanoseconds(self) -> None:
        from slack_cli_agent.engine.gemini_proto import _gemini_step_ts

        assert _gemini_step_ts(metadata_with_ts(1789754523)) == 1789754523.0

    def test_step_category_is_converted_to_a_role(self, tmp_path: Path) -> None:
        write_db(tmp_path, "S1", [
            (0, USER_STEP, metadata_with_ts(1), b""),
            (1, MODEL_STEP, metadata_with_ts(2), b""),
            (2, TOOL_STEP, metadata_with_ts(3), tool_payload("call_1", "list_dir")),
        ])
        events = GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1")

        assert [(event.role, event.kind) for event in events] == [
            ("user", "text"), ("assistant", "text"), ("assistant", "tool_use"),
        ]

    def test_contains_the_tool_names(self, tmp_path: Path) -> None:
        write_db(tmp_path, "S1", [
            (0, TOOL_STEP, metadata_with_ts(3), tool_payload("call_44010", "find_by_name")),
        ])
        events = GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1")

        assert events[0].brief == "find_by_name"

    def test_without_record_the_list_is_empty(self, tmp_path: Path) -> None:
        assert GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("없는세션") == []

    def test_discards_step_whose_time_could_not_be_read(self, tmp_path: Path) -> None:
        """An unreadable format lands here. Raising would break handling of a request that already finished."""
        write_db(tmp_path, "S1", [
            (0, USER_STEP, b"\xff\xff", b""),
            (1, MODEL_STEP, metadata_with_ts(1789754530), b""),
        ])
        events = GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1")

        assert [event.ts for event in events] == [1789754530.0]

    def test_warns_when_discarded_more_than_read(self, tmp_path: Path, caplog) -> None:
        """A silent empty list would look the same as today and nobody would notice."""
        write_db(tmp_path, "S1", [
            (0, USER_STEP, b"\xff\xff", b""),
            (1, MODEL_STEP, b"\xff\xff", b""),
            (2, TOOL_STEP, metadata_with_ts(3), b""),
        ])
        with caplog.at_level("WARNING"):
            GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1")

        assert any("기록 형식" in record.message for record in caplog.records)

    def test_no_exception_raised_even_if_file_is_broken(self, tmp_path: Path) -> None:
        conversations = tmp_path / ".gemini" / "antigravity-cli" / "conversations"
        conversations.mkdir(parents=True)
        (conversations / "S1.db").write_bytes("이것은 sqlite 가 아니다".encode())

        assert GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1") == []


class TestReportsToolTimeCannotBeSplit:
    """A Gemini transcript has tool call and result in one step, so they cannot be
    separated. Pretending otherwise makes the report claim 0.0 seconds of tool time.
    """

    def test_the_gemini_reader_cannot_separate_tool_time(self, tmp_path: Path) -> None:
        assert GeminiTranscriptReader(tmp_path / "일", home=tmp_path).splits_tool_time is False

    def test_the_gemini_reader_does_not_report_output_tokens(self, tmp_path: Path) -> None:
        """No token count exists in gen_metadata, executor_metadata or step_payload."""
        assert GeminiTranscriptReader(tmp_path / "일", home=tmp_path).reports_output_tokens is False

    def test_the_gemini_reader_does_not_report_cache_usage(self, tmp_path: Path) -> None:
        """Retry detection needs per-request cache usage; without it the column stays empty and looks
        like no retries."""
        assert GeminiTranscriptReader(tmp_path / "일", home=tmp_path).reports_cache_usage is False

    def test_distinct_readers_are_told_apart(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.transcript import ClaudeTranscriptReader

        reader = ClaudeTranscriptReader(tmp_path / "일", home=tmp_path)
        assert reader.splits_tool_time is True
        assert reader.reports_output_tokens is True


class TestAttachedToRegistry:
    """A reader that is built but not attached to the registry falls back to
    NullTranscriptReader and behaves as before; unit tests do not see that.
    """

    def test_gemini_name_gives_gemini_reader(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.transcript import TranscriptReaderRegistry

        reader = TranscriptReaderRegistry().create("gemini", tmp_path)

        assert isinstance(reader, GeminiTranscriptReader)

    def test_known_names_include_gemini(self) -> None:
        from slack_cli_agent.engine.transcript import TranscriptReaderRegistry

        assert "gemini" in TranscriptReaderRegistry().known_names()


class TestReadsDefensively:
    """The format is CLI-internal. Raising on malformed bytes would lose the whole
    report of a request that already finished.
    """

    def test_reads_even_with_unknown_field_before_clock_time(self, tmp_path: Path) -> None:
        """protobuf does not guarantee field order. Checking only the head bytes would drop
        everything the moment one field is added.
        """
        meta = field(9, b"\x01\x02") + metadata_with_ts(1789754523)
        write_db(tmp_path, "S1", [(0, USER_STEP, meta, b"")])

        events = GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1")

        assert [event.ts for event in events] == [1789754523.0]

    def test_discards_when_length_exceeds_remaining_bytes(self, tmp_path: Path) -> None:
        """Reading a truncated value as whole would invent content."""
        meta = b"\x0a\x40" + b"\x08\x01"
        write_db(tmp_path, "S1", [(0, USER_STEP, meta, b"")])

        assert GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1") == []

    def test_discards_an_unterminated_varint(self, tmp_path: Path) -> None:
        meta = b"\x0a\x03" + b"\x08\xff\xff"
        write_db(tmp_path, "S1", [(0, USER_STEP, meta, b"")])

        assert GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1") == []

    def test_varint_that_is_too_long_is_discarded(self, tmp_path: Path) -> None:
        """Without a length cap, broken bytes read as an absurd number."""
        inner = b"\x08" + b"\xff" * 12 + b"\x01"
        meta = b"\x0a" + varint(len(inner)) + inner
        write_db(tmp_path, "S1", [(0, USER_STEP, meta, b"")])

        assert GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1") == []

    def test_skips_fixed_width_field(self, tmp_path: Path) -> None:
        """Skipping wire type 5 (4 bytes) or 1 (8 bytes) wrongly shifts the following fields."""
        meta = b"\x0d\x01\x02\x03\x04" + b"\x11" + b"\x00" * 8 + metadata_with_ts(1789754530)
        write_db(tmp_path, "S1", [(0, USER_STEP, meta, b"")])

        events = GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1")

        assert [event.ts for event in events] == [1789754530.0]


    def test_discards_varint_over_64_bits(self, tmp_path: Path) -> None:
        """Even at 10 bytes, a last byte above 0x01 overflows 64 bits."""
        inner = b"\x08" + b"\x81" * 9 + b"\x02"
        meta = b"\x0a" + varint(len(inner)) + inner
        write_db(tmp_path, "S1", [(0, USER_STEP, meta, b"")])

        assert GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1") == []

    def test_epoch_0_also_viewed_as_clock_time(self, tmp_path: Path) -> None:
        """Treating 0 as missing would drop every 1970-01-01 record."""
        write_db(tmp_path, "S1", [
            (0, USER_STEP, metadata_with_ts(0), b""),
            (1, MODEL_STEP, metadata_with_ts(10), b""),
        ])
        events = GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1")

        assert [event.ts for event in events] == [0.0, 10.0]

    def test_reads_negative_time_as_signed_value(self, tmp_path: Path) -> None:
        """Timestamp.seconds is int64; without sign handling, pre-1970 becomes the far future."""
        inner = b"\x08" + varint((1 << 64) - 1)
        meta = b"\x0a" + varint(len(inner)) + inner
        write_db(tmp_path, "S1", [(0, USER_STEP, meta, b"")])

        events = GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1")

        assert [event.ts for event in events] == [-1.0]

    def test_does_not_read_after_it_when_group_comes_first(self, tmp_path: Path) -> None:
        """The CLI does not use deprecated groups. Stopping at one is the current choice,
        better than guessing a skip and reading a wrong field.
        """
        meta = b"\x0b" + metadata_with_ts(1789754530)
        write_db(tmp_path, "S1", [(0, USER_STEP, meta, b"")])

        assert GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1") == []


class TestPinnedByActualBytes:
    """A hand-built model alone would not fail when the CLI format changes; real
    captured bytes make a format change show up in the tests.
    """

    def _raw(self, name: str) -> bytes:
        return (Path(__file__).parent.parent / "fixtures" / "gemini" / name).read_bytes()

    def test_reads_clock_time_from_actual_metadata(self, tmp_path: Path) -> None:
        write_db(tmp_path, "S1", [
            (0, USER_STEP, self._raw("step0_type14.metadata.bin"), b""),
            (1, MODEL_STEP, self._raw("step1_type15.metadata.bin"), b""),
            (2, TOOL_STEP, self._raw("step2_type132.metadata.bin"), b""),
        ])
        events = GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1")

        # Dropping nanos would put all three steps on second boundaries and skew spans by up to 1 second each.
        assert [event.ts for event in events] == [
            1789754523.140929, 1789754523.203539, 1789754525.885261,
        ]

    def test_reads_tool_name_from_actual_payload(self, tmp_path: Path) -> None:
        write_db(tmp_path, "S1", [(
            0, TOOL_STEP,
            self._raw("step2_type132.metadata.bin"),
            self._raw("step2_type132.payload.bin"),
        )])
        events = GeminiTranscriptReader(tmp_path / "일", home=tmp_path).read("S1")

        assert events[0].brief == "find_by_name"
