from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from slack_cli_agent.auth.principal import Principal, TrustLevel
from slack_cli_agent.prompt.sections import CompositionContext, RosterSection
from slack_cli_agent.slack.roster import RosterBuilder


class _FakeSlackClient:

    def __init__(self, pages: list[dict[str, Any]] | None = None, error: Exception | None = None) -> None:
        self._pages = pages or []
        self._error = error
        self.calls: list[dict[str, Any]] = []

    def users_list(self, limit: int, cursor: str | None = None) -> dict[str, Any]:
        self.calls.append({"limit": limit, "cursor": cursor})
        if self._error is not None:
            raise self._error
        index = len(self.calls) - 1
        if index >= len(self._pages):
            return {"members": [], "response_metadata": {"next_cursor": ""}}
        return self._pages[index]


def _member(
    *,
    handle: str = "alice.kim",
    real_name: str = "김앨리스",
    is_bot: bool = False,
    is_app_user: bool = False,
    deleted: bool = False,
) -> dict[str, Any]:
    return {
        "name": handle,
        "profile": {"real_name": real_name},
        "is_bot": is_bot,
        "is_app_user": is_app_user,
        "deleted": deleted,
    }


def _page(members: list[dict[str, Any]], next_cursor: str = "") -> dict[str, Any]:
    return {"members": members, "response_metadata": {"next_cursor": next_cursor}}


class TestRosterBuilderFetch:
    def test_looks_up_all_pages_with_cursor_pagination(self, tmp_path: Path) -> None:
        client = _FakeSlackClient(
            pages=[
                _page([_member(handle="alice.kim", real_name="김앨리스")], next_cursor="c1"),
                _page([_member(handle="bob.lee", real_name="이밥")], next_cursor=""),
            ]
        )
        builder = RosterBuilder(client, tmp_path / "roster.md", now=lambda: 1_700_000_000.0)

        count = builder.refresh()

        assert count == 2
        assert client.calls[0]["cursor"] is None
        assert client.calls[1]["cursor"] == "c1"
        text = (tmp_path / "roster.md").read_text(encoding="utf-8")
        assert "alice.kim" in text
        assert "bob.lee" in text


class TestRosterBuilderFilters:
    def test_bot_users_are_excluded(self, tmp_path: Path) -> None:
        client = _FakeSlackClient(
            pages=[
                _page(
                    [
                        _member(handle="alice.kim", is_bot=True),
                        _member(handle="bob.lee", real_name="이밥"),
                    ]
                )
            ]
        )
        builder = RosterBuilder(client, tmp_path / "roster.md", now=lambda: 1_700_000_000.0)

        count = builder.refresh()

        assert count == 1
        text = (tmp_path / "roster.md").read_text(encoding="utf-8")
        assert "alice.kim" not in text
        assert "bob.lee" in text

    def test_app_user_is_excluded(self, tmp_path: Path) -> None:
        client = _FakeSlackClient(
            pages=[
                _page(
                    [
                        _member(handle="alice.kim", is_app_user=True),
                        _member(handle="bob.lee", real_name="이밥"),
                    ]
                )
            ]
        )
        builder = RosterBuilder(client, tmp_path / "roster.md", now=lambda: 1_700_000_000.0)

        builder.refresh()

        text = (tmp_path / "roster.md").read_text(encoding="utf-8")
        assert "alice.kim" not in text

    def test_excluded_when_the_handle_is_blank(self, tmp_path: Path) -> None:
        client = _FakeSlackClient(
            pages=[
                _page(
                    [
                        _member(handle="", real_name="김앨리스"),
                        _member(handle="bob.lee", real_name="이밥"),
                    ]
                )
            ]
        )
        builder = RosterBuilder(client, tmp_path / "roster.md", now=lambda: 1_700_000_000.0)

        count = builder.refresh()

        assert count == 1

    def test_empty_real_name_is_excluded(self, tmp_path: Path) -> None:
        client = _FakeSlackClient(
            pages=[
                _page(
                    [
                        _member(handle="alice.kim", real_name=""),
                        _member(handle="bob.lee", real_name="이밥"),
                    ]
                )
            ]
        )
        builder = RosterBuilder(client, tmp_path / "roster.md", now=lambda: 1_700_000_000.0)

        count = builder.refresh()

        assert count == 1

    def test_excluded_when_the_handle_equals_the_real_name(self, tmp_path: Path) -> None:
        client = _FakeSlackClient(
            pages=[
                _page(
                    [
                        _member(handle="alice.kim", real_name="alice.kim"),
                        _member(handle="bob.lee", real_name="이밥"),
                    ]
                )
            ]
        )
        builder = RosterBuilder(client, tmp_path / "roster.md", now=lambda: 1_700_000_000.0)

        count = builder.refresh()

        assert count == 1

    def test_excluded_when_the_handle_has_no_dot(self, tmp_path: Path) -> None:
        client = _FakeSlackClient(
            pages=[
                _page(
                    [
                        _member(handle="alice", real_name="김앨리스"),
                        _member(handle="bob.lee", real_name="이밥"),
                    ]
                )
            ]
        )
        builder = RosterBuilder(client, tmp_path / "roster.md", now=lambda: 1_700_000_000.0)

        count = builder.refresh()

        assert count == 1

    def test_departed_person_is_not_excluded_and_state_is_displayed(self, tmp_path: Path) -> None:
        client = _FakeSlackClient(
            pages=[_page([_member(handle="bob.lee", real_name="이밥", deleted=True)])]
        )
        builder = RosterBuilder(client, tmp_path / "roster.md", now=lambda: 1_700_000_000.0)

        count = builder.refresh()

        assert count == 1
        text = (tmp_path / "roster.md").read_text(encoding="utf-8")
        assert "bob.lee" in text
        assert "퇴사" in text
        lines = [line for line in text.splitlines() if line.startswith("| bob.lee")]
        assert len(lines) == 1
        assert "퇴사" in lines[0]


class TestRosterBuilderFailurePolicy:
    def test_a_lookup_exception_leaves_the_existing_file_unchanged(self, tmp_path: Path) -> None:
        output = tmp_path / "roster.md"
        output.write_text("기존 내용", encoding="utf-8")
        client = _FakeSlackClient(error=RuntimeError("조회 실패"))
        builder = RosterBuilder(client, output, now=lambda: 1_700_000_000.0)

        count = builder.refresh()

        assert count == 0
        assert output.read_text(encoding="utf-8") == "기존 내용"

    def test_empty_result_leaves_existing_file_as_is(self, tmp_path: Path) -> None:
        output = tmp_path / "roster.md"
        output.write_text("기존 내용", encoding="utf-8")
        client = _FakeSlackClient(pages=[_page([])])
        builder = RosterBuilder(client, output, now=lambda: 1_700_000_000.0)

        count = builder.refresh()

        assert count == 0
        assert output.read_text(encoding="utf-8") == "기존 내용"

    def test_a_successful_lookup_where_every_item_hits_a_rule_says_so(self, tmp_path: Path, caplog: Any) -> None:
        """Using the lookup-failure wording here would send readers to scopes or the network."""
        output = tmp_path / "roster.md"
        client = _FakeSlackClient(pages=[_page([_member(handle="example", real_name="홍길동")])])
        builder = RosterBuilder(client, output, now=lambda: 1_700_000_000.0)

        with caplog.at_level(logging.WARNING):
            assert builder.refresh() == 0

        [record] = [r.getMessage() for r in caplog.records]
        assert "1명" in record
        assert "0명" in record

    def test_uses_another_phrase_when_response_itself_is_empty(self, tmp_path: Path, caplog: Any) -> None:
        output = tmp_path / "roster.md"
        client = _FakeSlackClient(pages=[_page([])])
        builder = RosterBuilder(client, output, now=lambda: 1_700_000_000.0)

        with caplog.at_level(logging.WARNING):
            assert builder.refresh() == 0

        [record] = [r.getMessage() for r in caplog.records]
        assert "조회 결과가 비었다" in record

    def test_creates_output_directory_itself_if_missing(self, tmp_path: Path) -> None:
        output = tmp_path / "nested" / "roster.md"
        client = _FakeSlackClient(pages=[_page([_member(handle="bob.lee", real_name="이밥")])])
        builder = RosterBuilder(client, output, now=lambda: 1_700_000_000.0)

        count = builder.refresh()

        assert count == 1
        assert output.exists()


class TestRosterBuilderRendering:
    def test_table_is_sorted_by_handle(self, tmp_path: Path) -> None:
        client = _FakeSlackClient(
            pages=[
                _page(
                    [
                        _member(handle="zoe.park", real_name="박조이"),
                        _member(handle="alice.kim", real_name="김앨리스"),
                    ]
                )
            ]
        )
        builder = RosterBuilder(client, tmp_path / "roster.md", now=lambda: 1_700_000_000.0)

        builder.refresh()

        text = (tmp_path / "roster.md").read_text(encoding="utf-8")
        assert text.index("alice.kim") < text.index("zoe.park")

    def test_clock_injection_is_reflected(self, tmp_path: Path) -> None:
        client = _FakeSlackClient(pages=[_page([_member(handle="bob.lee", real_name="이밥")])])
        builder = RosterBuilder(client, tmp_path / "roster.md", now=lambda: 1_700_000_000.0)

        builder.refresh()

        text = (tmp_path / "roster.md").read_text(encoding="utf-8")
        assert "2023-11-15" in text


class TestRosterSection:
    def _ctx(self) -> CompositionContext:
        principal = Principal(
            user_id="U1", channel="C1", trust=TrustLevel.GENERAL, is_direct_message=False
        )
        return CompositionContext(principal=principal)

    def test_missing_file_emits_nothing(self, tmp_path: Path) -> None:
        section = RosterSection(tmp_path / "roster.md")

        assert section.applies_to(self._ctx()) is True
        assert section.render(self._ctx()) == ""

    def test_file_present_reports_path(self, tmp_path: Path) -> None:
        roster_path = tmp_path / "roster.md"
        roster_path.write_text("| 계정 핸들 | 이름 | 상태 |\n", encoding="utf-8")
        section = RosterSection(roster_path)

        rendered = section.render(self._ctx())

        assert str(roster_path) in rendered
        assert "계정 핸들 | 이름 | 상태" not in rendered


class TestHandlePatternAcceptedFromSettings:
    """The dot rule is a company handle format, so it is configurable from the profile; the default is unchanged."""

    def test_default_needs_a_dot_to_pass(self, tmp_path: Path) -> None:
        client = _FakeSlackClient(pages=[_page([_member(handle="alice", real_name="김앨리스")])])
        assert RosterBuilder(client, tmp_path / "roster.md").refresh() == 0

    def test_given_a_pattern_it_filters_by_that(self, tmp_path: Path) -> None:
        client = _FakeSlackClient(pages=[_page([_member(handle="alice", real_name="김앨리스")])])
        builder = RosterBuilder(client, tmp_path / "roster.md", handle_pattern="")
        assert builder.refresh() == 1
        assert "alice" in (tmp_path / "roster.md").read_text(encoding="utf-8")

    def test_does_not_build_roster_for_invalid_pattern(self, tmp_path: Path, caplog) -> None:
        client = _FakeSlackClient(pages=[_page([_member()])])
        with caplog.at_level(logging.WARNING):
            builder = RosterBuilder(client, tmp_path / "roster.md", handle_pattern="[")
            assert builder.refresh() == 0
        assert [r for r in caplog.records if "패턴" in r.getMessage()]
