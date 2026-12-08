"""Characterization tests for markdown conversion, splitting, verification and block building."""

from __future__ import annotations

import pytest

from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.render.blocks import BlockBuilder
from slack_cli_agent.render.markdown import MarkdownConverter
from slack_cli_agent.render.splitter import ContentSplitter
from slack_cli_agent.render.verifier import SplitVerifier


@pytest.fixture
def settings() -> RuntimeSettings:
    return RuntimeSettings()


@pytest.fixture
def converter() -> MarkdownConverter:
    return MarkdownConverter()


@pytest.fixture
def blocks() -> BlockBuilder:
    return BlockBuilder(bot_display_name="테스트봇")


@pytest.fixture
def splitter(settings: RuntimeSettings, blocks: BlockBuilder) -> ContentSplitter:
    return ContentSplitter(settings, blocks)


@pytest.fixture
def verifier(settings: RuntimeSettings) -> SplitVerifier:
    return SplitVerifier(settings)


class TestMarkdownConverter:
    def test_converts_double_asterisk_heading_link_and_preserves_inside_codeblock(self, converter: MarkdownConverter) -> None:
        text = '**굵게** 와 *기울임아님* 그리고 __밑줄__ 과 ***굵은기울임***\n# 헤딩1\n## 헤딩2\n• 점\n---\n[링크](https://example.com/a)\n```\n**코드안에서는안바뀜**\n```'
        assert converter.to_mrkdwn(text) == '*굵게* 와 *기울임아님* 그리고 _밑줄_ 과 *굵은기울임*\n*헤딩1*\n*헤딩2*\n- 점\n\n<https://example.com/a|링크>\n```\n**코드안에서는안바뀜**\n```'

    def test_unfolds_a_table_into_bullets(self, converter: MarkdownConverter) -> None:
        text = '머리말\n| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n꼬리말'
        assert converter.tables_to_bullets(text) == '머리말\n- 1 2\n- 3 4\n꼬리말'


class TestContentSplitter:
    def test_single_fragment_as_is_if_within_upper_bound(self, splitter: ContentSplitter) -> None:
        assert splitter.chunk('short text') == ['short text']

    def test_long_text_is_cut_at_line_boundaries(self, splitter: ContentSplitter) -> None:
        text = 'line0-xxxxxxxxxxxxxxxxxxxx\nline1-xxxxxxxxxxxxxxxxxxxx\nline2-xxxxxxxxxxxxxxxxxxxx\nline3-xxxxxxxxxxxxxxxxxxxx\nline4-xxxxxxxxxxxxxxxxxxxx\nline5-xxxxxxxxxxxxxxxxxxxx\nline6-xxxxxxxxxxxxxxxxxxxx\nline7-xxxxxxxxxxxxxxxxxxxx\nline8-xxxxxxxxxxxxxxxxxxxx\nline9-xxxxxxxxxxxxxxxxxxxx'
        assert splitter.chunk(text, 60) == ['line0-xxxxxxxxxxxxxxxxxxxx\nline1-xxxxxxxxxxxxxxxxxxxx', 'line2-xxxxxxxxxxxxxxxxxxxx\nline3-xxxxxxxxxxxxxxxxxxxx', 'line4-xxxxxxxxxxxxxxxxxxxx\nline5-xxxxxxxxxxxxxxxxxxxx', 'line6-xxxxxxxxxxxxxxxxxxxx\nline7-xxxxxxxxxxxxxxxxxxxx', 'line8-xxxxxxxxxxxxxxxxxxxx\nline9-xxxxxxxxxxxxxxxxxxxx']

    def test_chunks_break_only_at_table_code_block_quote_list_boundaries(self, splitter: ContentSplitter) -> None:
        text = '문단1\n문단2\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```python\nprint(1)\n```\n\n> 인용1\n> 인용2\n\n- 목록1\n- 목록2\n\n그냥문단'
        assert splitter.md_chunks(text) == ['문단1\n문단2\n\n| a | b |\n|---|---|\n| 1 | 2 |\n', '```python\nprint(1)\n```', '\n> 인용1\n> 인용2\n', '- 목록1\n- 목록2\n', '그냥문단']

    def test_each_table_fragment_reattaches_the_column_names_row(self, splitter: ContentSplitter) -> None:
        chunk_text = '| a | b |\n|---|---|\n| 0 | 0 |\n| 1 | 2 |\n| 2 | 4 |\n| 3 | 6 |\n| 4 | 8 |\n| 5 | 10 |\n| 6 | 12 |\n| 7 | 14 |\n| 8 | 16 |\n| 9 | 18 |\n| 10 | 20 |\n| 11 | 22 |\n| 12 | 24 |\n| 13 | 26 |\n| 14 | 28 |\n| 15 | 30 |\n| 16 | 32 |\n| 17 | 34 |\n| 18 | 36 |\n| 19 | 38 |'
        assert splitter.fit_chunk(chunk_text, 60) == ['| a | b |\n|---|---|\n| 0 | 0 |\n| 1 | 2 |\n| 2 | 4 |\n| 3 | 6 |', '| a | b |\n|---|---|\n| 4 | 8 |\n| 5 | 10 |\n| 6 | 12 |', '| a | b |\n|---|---|\n| 7 | 14 |\n| 8 | 16 |\n| 9 | 18 |', '| a | b |\n|---|---|\n| 10 | 20 |\n| 11 | 22 |\n| 12 | 24 |', '| a | b |\n|---|---|\n| 13 | 26 |\n| 14 | 28 |\n| 15 | 30 |', '| a | b |\n|---|---|\n| 16 | 32 |\n| 17 | 34 |\n| 18 | 36 |', '| a | b |\n|---|---|\n| 19 | 38 |']

    def test_closes_and_reopens_fence_for_each_code_block_fragment(self, splitter: ContentSplitter) -> None:
        chunk_text = '```python\nx = 0\nx = 1\nx = 2\nx = 3\nx = 4\nx = 5\nx = 6\nx = 7\nx = 8\nx = 9\nx = 10\nx = 11\nx = 12\nx = 13\nx = 14\nx = 15\nx = 16\nx = 17\nx = 18\nx = 19\n```'
        assert splitter.fit_chunk(chunk_text, 60) == ['```python\nx = 0\nx = 1\nx = 2\nx = 3\nx = 4\nx = 5\nx = 6\n```', '```python\nx = 7\nx = 8\nx = 9\nx = 10\nx = 11\nx = 12\nx = 13\n```', '```python\nx = 14\nx = 15\nx = 16\nx = 17\nx = 18\nx = 19\n```']

    def test_splits_quote_fragment_at_line_boundary(self, splitter: ContentSplitter) -> None:
        chunk_text = '> line 0\n> line 1\n> line 2\n> line 3\n> line 4\n> line 5\n> line 6\n> line 7\n> line 8\n> line 9\n> line 10\n> line 11\n> line 12\n> line 13\n> line 14\n> line 15\n> line 16\n> line 17\n> line 18\n> line 19'
        assert splitter.fit_chunk(chunk_text, 60) == ['> line 0\n> line 1\n> line 2\n> line 3\n> line 4\n> line 5', '> line 6\n> line 7\n> line 8\n> line 9\n> line 10\n> line 11', '> line 12\n> line 13\n> line 14\n> line 15\n> line 16\n> line 17', '> line 18\n> line 19']

    def test_a_single_long_line_without_line_breaks_is_cut_by_character_count(self, splitter: ContentSplitter) -> None:
        chunk_text = 'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'
        assert splitter.fit_chunk(chunk_text, 100) == ['xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx', 'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx', 'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx']

    def test_it_splits_respecting_the_places_divided_by_markers(self, splitter: ContentSplitter) -> None:
        text = '첫 부분입니다.\n<<<SPLIT>>>\n둘째 부분입니다.'
        assert splitter.split_for_blocks(text, 12000) == ['첫 부분입니다.\n둘째 부분입니다.']

    def test_splits_mechanically_if_upper_bound_exceeded(self, splitter: ContentSplitter) -> None:
        text = '이것은 0번째 줄\n이것은 1번째 줄\n이것은 2번째 줄\n이것은 3번째 줄\n이것은 4번째 줄\n이것은 5번째 줄\n이것은 6번째 줄\n이것은 7번째 줄\n이것은 8번째 줄\n이것은 9번째 줄\n이것은 10번째 줄\n이것은 11번째 줄\n이것은 12번째 줄\n이것은 13번째 줄\n이것은 14번째 줄\n이것은 15번째 줄\n이것은 16번째 줄\n이것은 17번째 줄\n이것은 18번째 줄\n이것은 19번째 줄\n이것은 20번째 줄\n이것은 21번째 줄\n이것은 22번째 줄\n이것은 23번째 줄\n이것은 24번째 줄\n이것은 25번째 줄\n이것은 26번째 줄\n이것은 27번째 줄\n이것은 28번째 줄\n이것은 29번째 줄\n이것은 30번째 줄\n이것은 31번째 줄\n이것은 32번째 줄\n이것은 33번째 줄\n이것은 34번째 줄\n이것은 35번째 줄\n이것은 36번째 줄\n이것은 37번째 줄\n이것은 38번째 줄\n이것은 39번째 줄\n이것은 40번째 줄\n이것은 41번째 줄\n이것은 42번째 줄\n이것은 43번째 줄\n이것은 44번째 줄\n이것은 45번째 줄\n이것은 46번째 줄\n이것은 47번째 줄\n이것은 48번째 줄\n이것은 49번째 줄\n이것은 50번째 줄\n이것은 51번째 줄\n이것은 52번째 줄\n이것은 53번째 줄\n이것은 54번째 줄\n이것은 55번째 줄\n이것은 56번째 줄\n이것은 57번째 줄\n이것은 58번째 줄\n이것은 59번째 줄\n이것은 60번째 줄\n이것은 61번째 줄\n이것은 62번째 줄\n이것은 63번째 줄\n이것은 64번째 줄\n이것은 65번째 줄\n이것은 66번째 줄\n이것은 67번째 줄\n이것은 68번째 줄\n이것은 69번째 줄\n이것은 70번째 줄\n이것은 71번째 줄\n이것은 72번째 줄\n이것은 73번째 줄\n이것은 74번째 줄\n이것은 75번째 줄\n이것은 76번째 줄\n이것은 77번째 줄\n이것은 78번째 줄\n이것은 79번째 줄\n이것은 80번째 줄\n이것은 81번째 줄\n이것은 82번째 줄\n이것은 83번째 줄\n이것은 84번째 줄\n이것은 85번째 줄\n이것은 86번째 줄\n이것은 87번째 줄\n이것은 88번째 줄\n이것은 89번째 줄\n이것은 90번째 줄\n이것은 91번째 줄\n이것은 92번째 줄\n이것은 93번째 줄\n이것은 94번째 줄\n이것은 95번째 줄\n이것은 96번째 줄\n이것은 97번째 줄\n이것은 98번째 줄\n이것은 99번째 줄\n이것은 100번째 줄\n이것은 101번째 줄\n이것은 102번째 줄\n이것은 103번째 줄\n이것은 104번째 줄\n이것은 105번째 줄\n이것은 106번째 줄\n이것은 107번째 줄\n이것은 108번째 줄\n이것은 109번째 줄\n이것은 110번째 줄\n이것은 111번째 줄\n이것은 112번째 줄\n이것은 113번째 줄\n이것은 114번째 줄\n이것은 115번째 줄\n이것은 116번째 줄\n이것은 117번째 줄\n이것은 118번째 줄\n이것은 119번째 줄\n이것은 120번째 줄\n이것은 121번째 줄\n이것은 122번째 줄\n이것은 123번째 줄\n이것은 124번째 줄\n이것은 125번째 줄\n이것은 126번째 줄\n이것은 127번째 줄\n이것은 128번째 줄\n이것은 129번째 줄\n이것은 130번째 줄\n이것은 131번째 줄\n이것은 132번째 줄\n이것은 133번째 줄\n이것은 134번째 줄\n이것은 135번째 줄\n이것은 136번째 줄\n이것은 137번째 줄\n이것은 138번째 줄\n이것은 139번째 줄\n이것은 140번째 줄\n이것은 141번째 줄\n이것은 142번째 줄\n이것은 143번째 줄\n이것은 144번째 줄\n이것은 145번째 줄\n이것은 146번째 줄\n이것은 147번째 줄\n이것은 148번째 줄\n이것은 149번째 줄\n이것은 150번째 줄\n이것은 151번째 줄\n이것은 152번째 줄\n이것은 153번째 줄\n이것은 154번째 줄\n이것은 155번째 줄\n이것은 156번째 줄\n이것은 157번째 줄\n이것은 158번째 줄\n이것은 159번째 줄\n이것은 160번째 줄\n이것은 161번째 줄\n이것은 162번째 줄\n이것은 163번째 줄\n이것은 164번째 줄\n이것은 165번째 줄\n이것은 166번째 줄\n이것은 167번째 줄\n이것은 168번째 줄\n이것은 169번째 줄\n이것은 170번째 줄\n이것은 171번째 줄\n이것은 172번째 줄\n이것은 173번째 줄\n이것은 174번째 줄\n이것은 175번째 줄\n이것은 176번째 줄\n이것은 177번째 줄\n이것은 178번째 줄\n이것은 179번째 줄\n이것은 180번째 줄\n이것은 181번째 줄\n이것은 182번째 줄\n이것은 183번째 줄\n이것은 184번째 줄\n이것은 185번째 줄\n이것은 186번째 줄\n이것은 187번째 줄\n이것은 188번째 줄\n이것은 189번째 줄\n이것은 190번째 줄\n이것은 191번째 줄\n이것은 192번째 줄\n이것은 193번째 줄\n이것은 194번째 줄\n이것은 195번째 줄\n이것은 196번째 줄\n이것은 197번째 줄\n이것은 198번째 줄\n이것은 199번째 줄\n이것은 200번째 줄\n이것은 201번째 줄\n이것은 202번째 줄\n이것은 203번째 줄\n이것은 204번째 줄\n이것은 205번째 줄\n이것은 206번째 줄\n이것은 207번째 줄\n이것은 208번째 줄\n이것은 209번째 줄\n이것은 210번째 줄\n이것은 211번째 줄\n이것은 212번째 줄\n이것은 213번째 줄\n이것은 214번째 줄\n이것은 215번째 줄\n이것은 216번째 줄\n이것은 217번째 줄\n이것은 218번째 줄\n이것은 219번째 줄\n이것은 220번째 줄\n이것은 221번째 줄\n이것은 222번째 줄\n이것은 223번째 줄\n이것은 224번째 줄\n이것은 225번째 줄\n이것은 226번째 줄\n이것은 227번째 줄\n이것은 228번째 줄\n이것은 229번째 줄\n이것은 230번째 줄\n이것은 231번째 줄\n이것은 232번째 줄\n이것은 233번째 줄\n이것은 234번째 줄\n이것은 235번째 줄\n이것은 236번째 줄\n이것은 237번째 줄\n이것은 238번째 줄\n이것은 239번째 줄\n이것은 240번째 줄\n이것은 241번째 줄\n이것은 242번째 줄\n이것은 243번째 줄\n이것은 244번째 줄\n이것은 245번째 줄\n이것은 246번째 줄\n이것은 247번째 줄\n이것은 248번째 줄\n이것은 249번째 줄\n이것은 250번째 줄\n이것은 251번째 줄\n이것은 252번째 줄\n이것은 253번째 줄\n이것은 254번째 줄\n이것은 255번째 줄\n이것은 256번째 줄\n이것은 257번째 줄\n이것은 258번째 줄\n이것은 259번째 줄\n이것은 260번째 줄\n이것은 261번째 줄\n이것은 262번째 줄\n이것은 263번째 줄\n이것은 264번째 줄\n이것은 265번째 줄\n이것은 266번째 줄\n이것은 267번째 줄\n이것은 268번째 줄\n이것은 269번째 줄\n이것은 270번째 줄\n이것은 271번째 줄\n이것은 272번째 줄\n이것은 273번째 줄\n이것은 274번째 줄\n이것은 275번째 줄\n이것은 276번째 줄\n이것은 277번째 줄\n이것은 278번째 줄\n이것은 279번째 줄\n이것은 280번째 줄\n이것은 281번째 줄\n이것은 282번째 줄\n이것은 283번째 줄\n이것은 284번째 줄\n이것은 285번째 줄\n이것은 286번째 줄\n이것은 287번째 줄\n이것은 288번째 줄\n이것은 289번째 줄\n이것은 290번째 줄\n이것은 291번째 줄\n이것은 292번째 줄\n이것은 293번째 줄\n이것은 294번째 줄\n이것은 295번째 줄\n이것은 296번째 줄\n이것은 297번째 줄\n이것은 298번째 줄\n이것은 299번째 줄\n이것은 300번째 줄\n이것은 301번째 줄\n이것은 302번째 줄\n이것은 303번째 줄\n이것은 304번째 줄\n이것은 305번째 줄\n이것은 306번째 줄\n이것은 307번째 줄\n이것은 308번째 줄\n이것은 309번째 줄\n이것은 310번째 줄\n이것은 311번째 줄\n이것은 312번째 줄\n이것은 313번째 줄\n이것은 314번째 줄\n이것은 315번째 줄\n이것은 316번째 줄\n이것은 317번째 줄\n이것은 318번째 줄\n이것은 319번째 줄\n이것은 320번째 줄\n이것은 321번째 줄\n이것은 322번째 줄\n이것은 323번째 줄\n이것은 324번째 줄\n이것은 325번째 줄\n이것은 326번째 줄\n이것은 327번째 줄\n이것은 328번째 줄\n이것은 329번째 줄\n이것은 330번째 줄\n이것은 331번째 줄\n이것은 332번째 줄\n이것은 333번째 줄\n이것은 334번째 줄\n이것은 335번째 줄\n이것은 336번째 줄\n이것은 337번째 줄\n이것은 338번째 줄\n이것은 339번째 줄\n이것은 340번째 줄\n이것은 341번째 줄\n이것은 342번째 줄\n이것은 343번째 줄\n이것은 344번째 줄\n이것은 345번째 줄\n이것은 346번째 줄\n이것은 347번째 줄\n이것은 348번째 줄\n이것은 349번째 줄\n이것은 350번째 줄\n이것은 351번째 줄\n이것은 352번째 줄\n이것은 353번째 줄\n이것은 354번째 줄\n이것은 355번째 줄\n이것은 356번째 줄\n이것은 357번째 줄\n이것은 358번째 줄\n이것은 359번째 줄\n이것은 360번째 줄\n이것은 361번째 줄\n이것은 362번째 줄\n이것은 363번째 줄\n이것은 364번째 줄\n이것은 365번째 줄\n이것은 366번째 줄\n이것은 367번째 줄\n이것은 368번째 줄\n이것은 369번째 줄\n이것은 370번째 줄\n이것은 371번째 줄\n이것은 372번째 줄\n이것은 373번째 줄\n이것은 374번째 줄\n이것은 375번째 줄\n이것은 376번째 줄\n이것은 377번째 줄\n이것은 378번째 줄\n이것은 379번째 줄\n이것은 380번째 줄\n이것은 381번째 줄\n이것은 382번째 줄\n이것은 383번째 줄\n이것은 384번째 줄\n이것은 385번째 줄\n이것은 386번째 줄\n이것은 387번째 줄\n이것은 388번째 줄\n이것은 389번째 줄\n이것은 390번째 줄\n이것은 391번째 줄\n이것은 392번째 줄\n이것은 393번째 줄\n이것은 394번째 줄\n이것은 395번째 줄\n이것은 396번째 줄\n이것은 397번째 줄\n이것은 398번째 줄\n이것은 399번째 줄'
        assert splitter.split_for_blocks(text, 500) == ['이것은 0번째 줄\n이것은 1번째 줄\n이것은 2번째 줄\n이것은 3번째 줄\n이것은 4번째 줄\n이것은 5번째 줄\n이것은 6번째 줄\n이것은 7번째 줄\n이것은 8번째 줄\n이것은 9번째 줄\n이것은 10번째 줄\n이것은 11번째 줄\n이것은 12번째 줄\n이것은 13번째 줄\n이것은 14번째 줄\n이것은 15번째 줄\n이것은 16번째 줄\n이것은 17번째 줄\n이것은 18번째 줄\n이것은 19번째 줄\n이것은 20번째 줄\n이것은 21번째 줄\n이것은 22번째 줄\n이것은 23번째 줄\n이것은 24번째 줄\n이것은 25번째 줄\n이것은 26번째 줄\n이것은 27번째 줄\n이것은 28번째 줄\n이것은 29번째 줄\n이것은 30번째 줄\n이것은 31번째 줄\n이것은 32번째 줄\n이것은 33번째 줄\n이것은 34번째 줄\n이것은 35번째 줄\n이것은 36번째 줄\n이것은 37번째 줄\n이것은 38번째 줄\n이것은 39번째 줄\n이것은 40번째 줄\n이것은 41번째 줄', '이것은 42번째 줄\n이것은 43번째 줄\n이것은 44번째 줄\n이것은 45번째 줄\n이것은 46번째 줄\n이것은 47번째 줄\n이것은 48번째 줄\n이것은 49번째 줄\n이것은 50번째 줄\n이것은 51번째 줄\n이것은 52번째 줄\n이것은 53번째 줄\n이것은 54번째 줄\n이것은 55번째 줄\n이것은 56번째 줄\n이것은 57번째 줄\n이것은 58번째 줄\n이것은 59번째 줄\n이것은 60번째 줄\n이것은 61번째 줄\n이것은 62번째 줄\n이것은 63번째 줄\n이것은 64번째 줄\n이것은 65번째 줄\n이것은 66번째 줄\n이것은 67번째 줄\n이것은 68번째 줄\n이것은 69번째 줄\n이것은 70번째 줄\n이것은 71번째 줄\n이것은 72번째 줄\n이것은 73번째 줄\n이것은 74번째 줄\n이것은 75번째 줄\n이것은 76번째 줄\n이것은 77번째 줄\n이것은 78번째 줄\n이것은 79번째 줄\n이것은 80번째 줄\n이것은 81번째 줄\n이것은 82번째 줄', '이것은 83번째 줄\n이것은 84번째 줄\n이것은 85번째 줄\n이것은 86번째 줄\n이것은 87번째 줄\n이것은 88번째 줄\n이것은 89번째 줄\n이것은 90번째 줄\n이것은 91번째 줄\n이것은 92번째 줄\n이것은 93번째 줄\n이것은 94번째 줄\n이것은 95번째 줄\n이것은 96번째 줄\n이것은 97번째 줄\n이것은 98번째 줄\n이것은 99번째 줄\n이것은 100번째 줄\n이것은 101번째 줄\n이것은 102번째 줄\n이것은 103번째 줄\n이것은 104번째 줄\n이것은 105번째 줄\n이것은 106번째 줄\n이것은 107번째 줄\n이것은 108번째 줄\n이것은 109번째 줄\n이것은 110번째 줄\n이것은 111번째 줄\n이것은 112번째 줄\n이것은 113번째 줄\n이것은 114번째 줄\n이것은 115번째 줄\n이것은 116번째 줄\n이것은 117번째 줄\n이것은 118번째 줄\n이것은 119번째 줄\n이것은 120번째 줄\n이것은 121번째 줄', '이것은 122번째 줄\n이것은 123번째 줄\n이것은 124번째 줄\n이것은 125번째 줄\n이것은 126번째 줄\n이것은 127번째 줄\n이것은 128번째 줄\n이것은 129번째 줄\n이것은 130번째 줄\n이것은 131번째 줄\n이것은 132번째 줄\n이것은 133번째 줄\n이것은 134번째 줄\n이것은 135번째 줄\n이것은 136번째 줄\n이것은 137번째 줄\n이것은 138번째 줄\n이것은 139번째 줄\n이것은 140번째 줄\n이것은 141번째 줄\n이것은 142번째 줄\n이것은 143번째 줄\n이것은 144번째 줄\n이것은 145번째 줄\n이것은 146번째 줄\n이것은 147번째 줄\n이것은 148번째 줄\n이것은 149번째 줄\n이것은 150번째 줄\n이것은 151번째 줄\n이것은 152번째 줄\n이것은 153번째 줄\n이것은 154번째 줄\n이것은 155번째 줄\n이것은 156번째 줄\n이것은 157번째 줄\n이것은 158번째 줄\n이것은 159번째 줄', '이것은 160번째 줄\n이것은 161번째 줄\n이것은 162번째 줄\n이것은 163번째 줄\n이것은 164번째 줄\n이것은 165번째 줄\n이것은 166번째 줄\n이것은 167번째 줄\n이것은 168번째 줄\n이것은 169번째 줄\n이것은 170번째 줄\n이것은 171번째 줄\n이것은 172번째 줄\n이것은 173번째 줄\n이것은 174번째 줄\n이것은 175번째 줄\n이것은 176번째 줄\n이것은 177번째 줄\n이것은 178번째 줄\n이것은 179번째 줄\n이것은 180번째 줄\n이것은 181번째 줄\n이것은 182번째 줄\n이것은 183번째 줄\n이것은 184번째 줄\n이것은 185번째 줄\n이것은 186번째 줄\n이것은 187번째 줄\n이것은 188번째 줄\n이것은 189번째 줄\n이것은 190번째 줄\n이것은 191번째 줄\n이것은 192번째 줄\n이것은 193번째 줄\n이것은 194번째 줄\n이것은 195번째 줄\n이것은 196번째 줄\n이것은 197번째 줄', '이것은 198번째 줄\n이것은 199번째 줄\n이것은 200번째 줄\n이것은 201번째 줄\n이것은 202번째 줄\n이것은 203번째 줄\n이것은 204번째 줄\n이것은 205번째 줄\n이것은 206번째 줄\n이것은 207번째 줄\n이것은 208번째 줄\n이것은 209번째 줄\n이것은 210번째 줄\n이것은 211번째 줄\n이것은 212번째 줄\n이것은 213번째 줄\n이것은 214번째 줄\n이것은 215번째 줄\n이것은 216번째 줄\n이것은 217번째 줄\n이것은 218번째 줄\n이것은 219번째 줄\n이것은 220번째 줄\n이것은 221번째 줄\n이것은 222번째 줄\n이것은 223번째 줄\n이것은 224번째 줄\n이것은 225번째 줄\n이것은 226번째 줄\n이것은 227번째 줄\n이것은 228번째 줄\n이것은 229번째 줄\n이것은 230번째 줄\n이것은 231번째 줄\n이것은 232번째 줄\n이것은 233번째 줄\n이것은 234번째 줄\n이것은 235번째 줄', '이것은 236번째 줄\n이것은 237번째 줄\n이것은 238번째 줄\n이것은 239번째 줄\n이것은 240번째 줄\n이것은 241번째 줄\n이것은 242번째 줄\n이것은 243번째 줄\n이것은 244번째 줄\n이것은 245번째 줄\n이것은 246번째 줄\n이것은 247번째 줄\n이것은 248번째 줄\n이것은 249번째 줄\n이것은 250번째 줄\n이것은 251번째 줄\n이것은 252번째 줄\n이것은 253번째 줄\n이것은 254번째 줄\n이것은 255번째 줄\n이것은 256번째 줄\n이것은 257번째 줄\n이것은 258번째 줄\n이것은 259번째 줄\n이것은 260번째 줄\n이것은 261번째 줄\n이것은 262번째 줄\n이것은 263번째 줄\n이것은 264번째 줄\n이것은 265번째 줄\n이것은 266번째 줄\n이것은 267번째 줄\n이것은 268번째 줄\n이것은 269번째 줄\n이것은 270번째 줄\n이것은 271번째 줄\n이것은 272번째 줄\n이것은 273번째 줄', '이것은 274번째 줄\n이것은 275번째 줄\n이것은 276번째 줄\n이것은 277번째 줄\n이것은 278번째 줄\n이것은 279번째 줄\n이것은 280번째 줄\n이것은 281번째 줄\n이것은 282번째 줄\n이것은 283번째 줄\n이것은 284번째 줄\n이것은 285번째 줄\n이것은 286번째 줄\n이것은 287번째 줄\n이것은 288번째 줄\n이것은 289번째 줄\n이것은 290번째 줄\n이것은 291번째 줄\n이것은 292번째 줄\n이것은 293번째 줄\n이것은 294번째 줄\n이것은 295번째 줄\n이것은 296번째 줄\n이것은 297번째 줄\n이것은 298번째 줄\n이것은 299번째 줄\n이것은 300번째 줄\n이것은 301번째 줄\n이것은 302번째 줄\n이것은 303번째 줄\n이것은 304번째 줄\n이것은 305번째 줄\n이것은 306번째 줄\n이것은 307번째 줄\n이것은 308번째 줄\n이것은 309번째 줄\n이것은 310번째 줄\n이것은 311번째 줄', '이것은 312번째 줄\n이것은 313번째 줄\n이것은 314번째 줄\n이것은 315번째 줄\n이것은 316번째 줄\n이것은 317번째 줄\n이것은 318번째 줄\n이것은 319번째 줄\n이것은 320번째 줄\n이것은 321번째 줄\n이것은 322번째 줄\n이것은 323번째 줄\n이것은 324번째 줄\n이것은 325번째 줄\n이것은 326번째 줄\n이것은 327번째 줄\n이것은 328번째 줄\n이것은 329번째 줄\n이것은 330번째 줄\n이것은 331번째 줄\n이것은 332번째 줄\n이것은 333번째 줄\n이것은 334번째 줄\n이것은 335번째 줄\n이것은 336번째 줄\n이것은 337번째 줄\n이것은 338번째 줄\n이것은 339번째 줄\n이것은 340번째 줄\n이것은 341번째 줄\n이것은 342번째 줄\n이것은 343번째 줄\n이것은 344번째 줄\n이것은 345번째 줄\n이것은 346번째 줄\n이것은 347번째 줄\n이것은 348번째 줄\n이것은 349번째 줄', '이것은 350번째 줄\n이것은 351번째 줄\n이것은 352번째 줄\n이것은 353번째 줄\n이것은 354번째 줄\n이것은 355번째 줄\n이것은 356번째 줄\n이것은 357번째 줄\n이것은 358번째 줄\n이것은 359번째 줄\n이것은 360번째 줄\n이것은 361번째 줄\n이것은 362번째 줄\n이것은 363번째 줄\n이것은 364번째 줄\n이것은 365번째 줄\n이것은 366번째 줄\n이것은 367번째 줄\n이것은 368번째 줄\n이것은 369번째 줄\n이것은 370번째 줄\n이것은 371번째 줄\n이것은 372번째 줄\n이것은 373번째 줄\n이것은 374번째 줄\n이것은 375번째 줄\n이것은 376번째 줄\n이것은 377번째 줄\n이것은 378번째 줄\n이것은 379번째 줄\n이것은 380번째 줄\n이것은 381번째 줄\n이것은 382번째 줄\n이것은 383번째 줄\n이것은 384번째 줄\n이것은 385번째 줄\n이것은 386번째 줄\n이것은 387번째 줄', '이것은 388번째 줄\n이것은 389번째 줄\n이것은 390번째 줄\n이것은 391번째 줄\n이것은 392번째 줄\n이것은 393번째 줄\n이것은 394번째 줄\n이것은 395번째 줄\n이것은 396번째 줄\n이것은 397번째 줄\n이것은 398번째 줄\n이것은 399번째 줄']

    def test_a_short_fragment_is_appended_to_the_previous_fragment(self, splitter: ContentSplitter) -> None:
        parts = ['앞부분', '짧', '충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문']
        forced = [False, False, False]
        assert splitter.merge_tiny(parts, forced, 12000, 500) == ['앞부분\n짧\n충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문충분히긴본문']

    def test_a_short_fragment_cut_on_purpose_by_a_marker_is_not_joined(self, splitter: ContentSplitter) -> None:
        parts = ['첫부분', '마커로갈린짧은둘째']
        forced = [False, True]
        assert splitter.merge_tiny(parts, forced, 12000, 500) == ['첫부분', '마커로갈린짧은둘째']


class TestSplitVerifier:
    def test_a_normal_split_has_no_problem(self, verifier: SplitVerifier) -> None:
        assert verifier.verify_chunks('본문내용입니다', ['본문내용입니다']) == []

    def test_catches_it_as_a_problem_when_the_table_has_no_column_names_row(self, verifier: SplitVerifier) -> None:
        body = '| a | b |\n|---|---|\n| 1 | 2 |'
        (problem,) = verifier.verify_chunks(body, ['| a | b |\n|---|---|', '| 1 | 2 |'])
        assert problem.reason == '1번 조각 표 열 이름 행 없음'

    @pytest.mark.parametrize("separator_row", [
        "|---|---|",
        "| --- | --- |",
        "|:---|---:|",
        "| :--- | :---: |",
        "| - | - |",
        "|-|-|",
    ])
    def test_all_separator_row_shapes_in_use_pass(self, verifier: SplitVerifier, separator_row: str) -> None:
        """Models emit '| --- | --- |'; rejecting the space after the pipe sends every table to safe fallback."""
        body = f"| a | b |\n{separator_row}\n| 1 | 2 |"
        assert verifier.verify_chunks(body, [body]) == []

    def test_still_catches_when_a_non_divider_row_arrives(self, verifier: SplitVerifier) -> None:
        body = "| a | b |\n|---|---|\n| 1 | 2 |\n꼬리말"
        (problem,) = verifier.verify_chunks(body, ["| a | b |\n|---|---|", "| 1 | 2 |\n꼬리말"])
        assert problem.reason == "1번 조각 표 열 이름 행 없음"

    def test_table_without_column_names_already_in_original_text_is_not_due_to_splitting(self, verifier: SplitVerifier) -> None:
        """Safe fallback cannot restore a header row the source never had, so it would only lose formatting."""
        body = "| 대상 | 파일 |\n| 진행 표시 | progress.py |"
        assert verifier.verify_chunks(body, [body]) == []

    def test_catches_split_that_strips_column_names_row(self, verifier: SplitVerifier) -> None:
        body = "| a | b |\n|---|---|\n| 1 | 2 |"
        problem = verifier.verify_chunks(body, ["| a | b |\n|---|---|", "| 1 | 2 |"])
        assert [p.reason for p in problem] == ["1번 조각 표 열 이름 행 없음"]

    def test_unbalanced_code_block_fence_is_caught_as_problem(self, verifier: SplitVerifier) -> None:
        body = '```python\nprint(1)\n```'
        (problem,) = verifier.verify_chunks(body, ['```python\nprint(1)'])
        assert problem.reason == '0번 조각 코드블록 펜스 짝 안 맞음'

    def test_original_text_that_already_left_fence_unclosed_is_not_due_to_splitting(self, verifier: SplitVerifier) -> None:
        """A model that opens a fence and stops would fall to safe fallback even without any split."""
        body = "설명\n```python\nprint(1)"
        assert verifier.verify_chunks(body, [body]) == []

    def test_catches_if_original_text_is_paired_even_if_split_cuts_fence(self, verifier: SplitVerifier) -> None:
        body = "```python\nprint(1)\n```"
        problem = verifier.verify_chunks(body, ["```python\nprint(1)", "```"])
        assert [p.reason for p in problem] == [
            "0번 조각 코드블록 펜스 짝 안 맞음", "1번 조각 코드블록 펜스 짝 안 맞음",
        ]

    def test_catches_it_as_a_problem_if_content_is_largely_lost(self, verifier: SplitVerifier) -> None:
        text = '가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가'
        chunks_out = ['가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가가']
        (problem,) = verifier.verify_chunks(text, chunks_out)
        assert problem.reason == '내용 유실 의심 1000 -> 100'

    def test_table_problem_carries_the_line_and_number(self, verifier: SplitVerifier) -> None:
        """The reason name alone is not reproducible; the offending line and number must be carried."""
        body = "머리말\n| a | b |\n|---|---|\n| 1 | 2 |\n꼬리말"
        (problem,) = verifier.verify_chunks(body, ["머리말\n| 1 | 2 |\n꼬리말"])
        assert problem.reason == "0번 조각 표 열 이름 행 없음"
        assert problem.line_no == 2
        assert "| 1 | 2 |" in problem.excerpt
        # Neighbouring lines included: the offending line alone does not show why it read that way
        assert "머리말" in problem.excerpt and "꼬리말" in problem.excerpt

    def test_fence_problem_carries_the_opening_line(self, verifier: SplitVerifier) -> None:
        body = "설명\n```python\nprint(1)\n```"
        (problem,) = verifier.verify_chunks(body, ["설명\n```python\nprint(1)"])
        assert problem.reason == "0번 조각 코드블록 펜스 짝 안 맞음"
        assert problem.line_no == 2
        assert "```python" in problem.excerpt

    def test_a_reason_not_tied_to_a_line_has_no_number(self, verifier: SplitVerifier) -> None:
        """Content loss belongs to the whole chunk; forcing a line number would blame an unrelated line."""
        body = "가" * 1000
        (problem,) = verifier.verify_chunks(body, ["가" * 100])
        assert problem.line_no is None
        assert problem.excerpt == ""

    def test_a_safe_fallback_on_review_failure_cuts_only_at_line_boundaries(self, verifier: SplitVerifier) -> None:
        text = '줄0\n줄1\n줄2\n줄3\n줄4\n줄5\n줄6\n줄7\n줄8\n줄9\n줄10\n줄11\n줄12\n줄13\n줄14\n줄15\n줄16\n줄17\n줄18\n줄19\n줄20\n줄21\n줄22\n줄23\n줄24\n줄25\n줄26\n줄27\n줄28\n줄29\n줄30\n줄31\n줄32\n줄33\n줄34\n줄35\n줄36\n줄37\n줄38\n줄39\n줄40\n줄41\n줄42\n줄43\n줄44\n줄45\n줄46\n줄47\n줄48\n줄49'
        assert verifier.safe_fallback(text, 40) == ['줄0\n줄1\n줄2\n줄3\n줄4\n줄5\n줄6\n줄7\n줄8\n줄9\n줄10\n줄11', '줄12\n줄13\n줄14\n줄15\n줄16\n줄17\n줄18\n줄19\n줄20\n줄21', '줄22\n줄23\n줄24\n줄25\n줄26\n줄27\n줄28\n줄29\n줄30\n줄31', '줄32\n줄33\n줄34\n줄35\n줄36\n줄37\n줄38\n줄39\n줄40\n줄41', '줄42\n줄43\n줄44\n줄45\n줄46\n줄47\n줄48\n줄49']

    def test_inserts_blank_lines_before_and_after_a_table(self, verifier: SplitVerifier) -> None:
        text = '문단\n| a | b |\n| 1 | 2 |\n다음문단'
        assert verifier.separate_tables(text) == '문단\n\n| a | b |\n| 1 | 2 |\n\n다음문단'

    def test_table_inside_code_fence_is_left_alone(self, verifier: SplitVerifier) -> None:
        text = '```\n| a | b |\n| 1 | 2 |\n```'
        assert verifier.separate_tables(text) == '```\n| a | b |\n| 1 | 2 |\n```'

    def test_invalid_blocks_reason_is_judged_as_refusal(self, verifier: SplitVerifier) -> None:
        class FakeExc(Exception):
            def __init__(self, error: str) -> None:
                self.response = {"error": error}

        assert verifier.blocks_rejected(FakeExc("invalid_blocks")) is True

    def test_a_different_reason_is_not_judged_as_a_refusal(self, verifier: SplitVerifier) -> None:
        class FakeExc(Exception):
            def __init__(self, error: str) -> None:
                self.response = {"error": error}

        assert verifier.blocks_rejected(FakeExc("something_else")) is False

    def test_separates_block_count_limit_from_other_form_errors(self, verifier: SplitVerifier) -> None:
        """Block-count overflow is fixed by splitting smaller; other format errors are not."""

        class FakeExc(Exception):
            def __init__(self, error: str) -> None:
                self.response: dict = {"error": error}

        limit = FakeExc("invalid_blocks")
        limit.response["errors"] = ["no more than 50 items allowed [json-pointer:/blocks]"]
        assert verifier.block_limit_exceeded(limit) is True

        form = FakeExc("invalid_blocks")
        form.response["errors"] = ["must be less than 3001 characters [json-pointer:/blocks/0/text]"]
        assert verifier.block_limit_exceeded(form) is False
        assert verifier.block_limit_exceeded(FakeExc("something_else")) is False

    def test_no_exception_raised_even_without_response_attribute(self, verifier: SplitVerifier) -> None:
        assert verifier.blocks_rejected(Exception("invalid_blocks in str")) is False


class TestBlockBuilder:
    def test_removes_markers_inside_tables_and_code_blocks_but_keeps_ordinary_paragraph_markers(self, blocks: BlockBuilder) -> None:
        text = '| a | b |\n<<<SPLIT>>>\n| c | d |\n\n일반문단\n<<<SPLIT>>>\n다음문단\n```\n코드1\n<<<SPLIT>>>\n코드2\n```'
        assert blocks.clean_markers(text) == '| a | b |\n| c | d |\n\n일반문단\n<<<SPLIT>>>\n다음문단\n```\n코드1\n코드2\n```'

    def test_the_preview_skips_headings_and_display_characters_and_picks_the_first_sentence(self, blocks: BlockBuilder) -> None:
        text = '# 헤딩\n\n**굵은** 본문 첫줄입니다 [링크](http://a.com)'
        assert blocks.preview(text) == '굵은 본문 첫줄입니다 링크'

    def test_replaces_with_bot_name_if_body_entirely_absent(self, blocks: BlockBuilder) -> None:
        assert blocks.preview("") == "테스트봇 답변"

    def test_an_answer_with_only_a_title_uses_the_title_as_the_preview(self, blocks: BlockBuilder) -> None:
        """Preview is the only text shown in the notification; the bot name tells the reader nothing."""
        assert blocks.preview("## 배포 결과\n\n### 요약") == "배포 결과"

    def test_a_reply_with_only_a_table_uses_the_first_row_cells(self, blocks: BlockBuilder) -> None:
        assert blocks.preview("| 대상 | 파일 |\n| 진행 표시 | progress.py |") == "대상 · 파일"

    def test_divider_row_is_not_used_as_preview(self, blocks: BlockBuilder) -> None:
        """A chunk cut mid-table starts with the separator row, and '--- · ---' means nothing in a notification."""
        assert blocks.preview("| --- | --- |\n| 1 | 2 |") == "1 · 2"

    @pytest.mark.parametrize("separator_row", ["| :---: | ---: |", "|:--|--:|", "| --- | --- |"])
    def test_separator_rows_with_alignment_notation_are_also_filtered(self, blocks: BlockBuilder, separator_row: str) -> None:
        """Stripping dashes only does not catch rows with alignment colons."""
        assert blocks.preview(f"{separator_row}\n| 1 | 2 |") == "1 · 2"

    def test_plain_text_line_takes_priority_when_present(self, blocks: BlockBuilder) -> None:
        """The first body line says what the answer is better than the heading does."""
        assert blocks.preview("# 제목\n\n본문 첫 줄") == "본문 첫 줄"

    def test_splits_a_short_trailing_quote_line_off_as_a_sub_line(self, blocks: BlockBuilder) -> None:
        text = '본문입니다\n두번째줄\n> 걸린시간: 3초\n> 기준: 2026-09-14'
        assert blocks.split_context(text) == ('본문입니다\n두번째줄', '걸린시간: 3초\n기준: 2026-09-14')

    def test_auxiliary_line_is_blank_when_no_quote(self, blocks: BlockBuilder) -> None:
        text = '본문만있고인용없음'
        assert blocks.split_context(text) == ('본문만있고인용없음', '')

    def test_does_not_trim_when_quote_is_longer_than_upper_bound(self, blocks: BlockBuilder) -> None:
        text = '본문\n> xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'
        assert blocks.split_context(text) == ('본문\n> xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx', '')


class TestDoubleSeparateTablesBeforeAndAfterSplit:
    """Regression: rejoining chunks dropped the blank line before a table, so separate_tables must run twice."""

    def test_blank_line_between_table_and_paragraph_is_kept_only_if_separate_tables_called_again_after_split(
        self, splitter: ContentSplitter, verifier: SplitVerifier
    ) -> None:
        text = '문단설명\n| a | b |\n|---|---|\n| 1 | 2 |\n다음문단'
        once = verifier.separate_tables(text)
        parts = splitter.split_for_blocks(once, 12000)
        twice = [verifier.separate_tables(p) for p in parts]
        assert twice == ['문단설명\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n다음문단']
        # Without the blank line Slack reads the preceding paragraph as a table row
        assert "| a | b |\n\n" not in "".join(twice) or "\n\n| a | b |" in "".join(twice)


class TestLimitDefaults:
    def test_slack_chunk_upper_bound_is_3500_chars(self, settings: RuntimeSettings) -> None:
        assert settings.slack_chunk == 3500

    def test_the_markdown_block_limit_is_12000_chars(self, settings: RuntimeSettings) -> None:
        assert settings.markdown_block_limit == 12000



class TestBlockCountLimit:
    """Slack expands markdown blocks server-side: each heading and each table is one block,
    and more than 50 rejects the whole post as invalid_blocks. Paragraphs, code, quotes
    and lists merge regardless of count."""

    def _title_and_table(self, n: int) -> str:
        return "\n\n".join(f"## 제목 {i}\n\n| a | b |\n| --- | --- |\n| 1 | 2 |" for i in range(n))

    def test_only_the_title_and_table_count_as_blocks(self) -> None:
        from slack_cli_agent.render.splitter import block_cost

        assert block_cost("## 제목\n\n문단입니다.") == 2
        assert block_cost("\n\n".join(f"문단 {i}." for i in range(50))) == 1
        assert block_cost("| a | b |\n| --- | --- |\n| 1 | 2 |") == 1

    def test_body_over_upper_bound_splits_into_multiple_fragments(self, splitter: ContentSplitter) -> None:
        from slack_cli_agent.render.splitter import MAX_BLOCKS, block_cost

        chunks = splitter.split_for_blocks(self._title_and_table(60))
        assert len(chunks) > 1
        assert all(block_cost(c) <= MAX_BLOCKS for c in chunks)

    def test_appending_a_short_fragment_still_respects_the_upper_bound(self, splitter: ContentSplitter) -> None:
        from slack_cli_agent.render.splitter import MAX_BLOCKS, block_cost

        # # Both are under 500 chars so merge_tiny would merge them, but merged they exceed the limit.
        parts = ["\n".join(f"## 제목 {i}" for i in range(40)), "\n".join(f"## 끝 {i}" for i in range(10))]
        merged = splitter.merge_tiny(parts, [False, False], 12000)
        assert all(block_cost(c) <= MAX_BLOCKS for c in merged)

    def test_safe_fallback_also_keeps_upper_bound(self, verifier: SplitVerifier) -> None:
        from slack_cli_agent.render.splitter import MAX_BLOCKS, block_cost

        chunks = verifier.safe_fallback(self._title_and_table(60))
        assert all(block_cost(c) <= MAX_BLOCKS for c in chunks)


class TestValidatorMasksCodeContext:
    """Code contexts must be masked, or table examples inside them are misjudged and the post falls back to safe_fallback."""

    def test_table_example_in_code_block_is_not_seen_as_table(self, verifier: SplitVerifier) -> None:
        body = (
            "아래 형식으로 바꿉니다.\n\n"
            "```markdown\n"
            "## 고칠 대상\n"
            "| 대상 | 파일 | 바꿀 내용 |\n"
            "```\n\n"
            "제목을 고정하면 비교가 됩니다."
        )
        assert verifier.verify_chunks(body, [body]) == []

    def test_inline_code_in_the_middle_of_a_sentence_is_not_counted_as_a_fence(self, verifier: SplitVerifier) -> None:
        body = "응답 안에 ` ```slack-blocks ` 펜스로 JSON 을 넣으면 그것을 꺼냅니다."
        assert verifier.verify_chunks(body, [body]) == []

    def test_a_really_unclosed_fence_is_still_caught(self, verifier: SplitVerifier) -> None:
        body = "설명\n\n```python\nprint(1)\n```"
        fragment = ["설명\n\n```python\nprint(1)\n"]
        assert "0번 조각 코드블록 펜스 짝 안 맞음" in [p.reason for p in verifier.verify_chunks(body, fragment)]

    def test_table_without_column_names_outside_code_block_is_still_caught(self, verifier: SplitVerifier) -> None:
        body = "설명\n\n| 대상 | 파일 |\n|---|---|\n| 가 | 나 |"
        fragment = ["설명\n\n| 대상 | 파일 |\n|---|---|", "| 가 | 나 |"]
        assert "1번 조각 표 열 이름 행 없음" in [p.reason for p in verifier.verify_chunks(body, fragment)]
