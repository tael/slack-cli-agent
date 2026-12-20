from __future__ import annotations

from slack_cli_agent.render.table import as_table, cell


class TestTableAssemblyHelper:
    def test_cell_substitutes_pipe_and_newline(self) -> None:
        assert cell("a|b\nc") == "a/b c"

    def test_cell_replaces_blank_value_with_dash(self) -> None:
        assert cell("") == "-"

    def test_as_table_empty_list_gives_empty_string(self) -> None:
        assert as_table([]) == ""

    def test_as_table_builds_pipe_table(self) -> None:
        rows = [("a", "b|c\nd"), ("e", "")]
        assert as_table(rows) == "| 항목 | 값 |\n|---|---|\n| a | b/c d |\n| e | - |"

    def test_the_header_can_be_changed(self) -> None:
        assert as_table([("a", "b")], head=("왼", "오")) == "| 왼 | 오 |\n|---|---|\n| a | b |"

    def test_a_long_url_becomes_a_label_link(self) -> None:
        url = "https://example.slack.com/archives/C0EXAMPLE01/p1794540142293209?thread_ts=1794534205.728389"
        assert cell(url) == f"[링크]({url})"

    def test_short_value_is_left_as_is(self) -> None:
        assert cell("private-example") == "private-example"
