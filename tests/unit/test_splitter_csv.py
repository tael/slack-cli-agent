"""csv code block to BOM file conversion and `<<<SPLIT>>>` multi-post splitting.

A csv block is always uploaded as a file regardless of length. Slack upload is
out of scope; only pure conversion results (filename, BOM bytes, leftover body notice) are checked.
"""

from __future__ import annotations

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.render.blocks import SPLIT_MARKER, BlockBuilder
from slack_cli_agent.render.splitter import ContentSplitter, CsvFilePayload, extract_csv_blocks


@pytest.fixture
def settings() -> RuntimeSettings:
    return RuntimeSettings()


@pytest.fixture
def blocks() -> BlockBuilder:
    return BlockBuilder(bot_display_name="테스트봇")


@pytest.fixture
def splitter(settings: RuntimeSettings, blocks: BlockBuilder) -> ContentSplitter:
    return ContentSplitter(settings, blocks)


class TestExtractCsvBlocks:
    def test_converts_csv_block_to_file_with_bom(self) -> None:
        text = "결과입니다.\n```csv\n이름,나이\n철수,10\n```"
        out, payloads = extract_csv_blocks(text)
        assert len(payloads) == 1
        payload = payloads[0]
        assert isinstance(payload, CsvFilePayload)
        assert payload.filename.endswith(".csv")
        assert payload.content.startswith(b"\xef\xbb\xbf")
        assert payload.content.decode("utf-8-sig") == "이름,나이\n철수,10\n"
        assert "```csv" not in out
        assert payload.filename in out

    def test_a_short_csv_is_converted_regardless_of_length(self) -> None:
        """Unlike the general snippet rule that leaves short blocks alone, csv always becomes a file."""
        text = "```csv\na,b\n```"
        out, payloads = extract_csv_blocks(text)
        assert len(payloads) == 1
        assert "```" not in out

    def test_non_csv_code_block_left_alone(self) -> None:
        text = "쿼리입니다.\n```sql\nSELECT 1\n```"
        out, payloads = extract_csv_blocks(text)
        assert payloads == []
        assert out == text

    def test_multiple_csv_blocks_each_get_different_file_name(self) -> None:
        text = "```csv\na,b\n```\n그리고\n```csv\nc,d\n```"
        _out, payloads = extract_csv_blocks(text)
        assert len(payloads) == 2
        assert payloads[0].filename != payloads[1].filename
        assert len({p.filename for p in payloads}) == 2

    def test_mixed_csv_and_other_language_changes_only_csv(self) -> None:
        text = "```python\nprint(1)\n```\n```csv\na,b\n1,2\n```"
        out, payloads = extract_csv_blocks(text)
        assert len(payloads) == 1
        assert "```python" in out
        assert "```csv" not in out

    def test_returns_an_empty_list_when_there_is_no_marker(self) -> None:
        out, payloads = extract_csv_blocks("그냥 답변입니다")
        assert out == "그냥 답변입니다"
        assert payloads == []


class TestSplitMarker:
    """<<<SPLIT>>> is the boundary that splits one response into several posts.

    If both pieces are short, merge_tiny merges them again -- already locked behavior
    (see the marker-split test in test_render.py). Here both exceed the merge
    threshold (floor=500 chars) to exercise the path that really splits into separate posts.
    """

    def test_split_marker_divides_into_several_fragments(self, splitter: ContentSplitter) -> None:
        first, second = "가" * 600, "나" * 600
        text = f"{first}{SPLIT_MARKER}{second}"
        chunks = splitter.split_for_blocks(text)
        assert len(chunks) == 2
        assert chunks[0] == first
        assert chunks[1] == second

    def test_no_marker_string_remains_in_split_fragments(self, splitter: ContentSplitter) -> None:
        first, second, third = "가" * 600, "나" * 600, "다" * 600
        text = f"{first}{SPLIT_MARKER}{second}{SPLIT_MARKER}{third}"
        chunks = splitter.split_for_blocks(text)
        assert len(chunks) == 3
        assert all(SPLIT_MARKER not in c for c in chunks)

    def test_without_a_marker_it_is_one_fragment(self, splitter: ContentSplitter) -> None:
        chunks = splitter.split_for_blocks("그냥 답변입니다")
        assert chunks == ["그냥 답변입니다"]
