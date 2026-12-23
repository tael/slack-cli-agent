"""The block log nothing writes any more must not sit beside the live one."""

from __future__ import annotations

from slack_cli_agent.guard import finish_hook

OLD = "finish-hook-blocks.jsonl"
LIVE = "finish-hook-verify.jsonl"


def test_old_block_log_is_renamed_with_its_records_when_a_record_is_written(tmp_path):
    (tmp_path / OLD).write_text("old\n", encoding="utf-8")
    finish_hook._log_verify(tmp_path, {"finding": "gave_up"})
    assert not (tmp_path / OLD).exists()
    assert (tmp_path / (OLD + ".retired")).read_text(encoding="utf-8") == "old\n"
    assert "gave_up" in (tmp_path / LIVE).read_text(encoding="utf-8")


def test_an_earlier_retired_log_is_not_overwritten(tmp_path):
    (tmp_path / OLD).write_text("new\n", encoding="utf-8")
    (tmp_path / (OLD + ".retired")).write_text("first\n", encoding="utf-8")
    finish_hook._log_verify(tmp_path, {"finding": "offer"})
    assert (tmp_path / (OLD + ".retired")).read_text(encoding="utf-8") == "first\n"
    assert (tmp_path / OLD).read_text(encoding="utf-8") == "new\n"


def test_writing_works_without_an_old_log(tmp_path):
    finish_hook._log_verify(tmp_path, {"finding": "offer"})
    assert [p.name for p in tmp_path.iterdir()] == [LIVE]
