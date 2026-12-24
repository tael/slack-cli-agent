"""The owner gets exceptions once, a daily summary, and nothing when GitHub cannot be read."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import owner_report

from slack_cli_agent.core.timezones import KST

NOW = datetime(2030, 1, 10, 8, 0, tzinfo=KST)


def _post(body: str, written: datetime = NOW, author: str = "OWNER") -> dict[str, Any]:
    return {"body": body, "createdAt": written.isoformat(), "authorAssociation": author}


def _issue(
    number: int, *names: str, body: str = "", updated: datetime = NOW, comments: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    return {
        **_post(body), "number": number, "title": f"title {number}", "url": f"https://example.test/{number}",
        "updatedAt": updated.isoformat(), "labels": {"nodes": [{"name": n} for n in names]},
        "comments": {"nodes": list(comments)},
    }


class FakeGh:
    def __init__(self, *open_issues: dict[str, Any], epics: tuple[dict[str, Any], ...] = (),
                 prs: tuple[dict[str, Any], ...] = ()) -> None:
        self.open = list(open_issues)
        self.epics = list(epics)
        self.prs = list(prs)
        self.sub_states = ["closed"]

    def __call__(self, cmd: list[str]) -> str:
        if "graphql" not in cmd:
            return json.dumps([{"state": s} for s in self.sub_states])
        nodes = {"open": self.open, "prs": self.prs, "closed": [], "epics": self.epics}
        page = {"hasNextPage": False, "endCursor": None}
        return json.dumps({"data": {"repository": {k: {"nodes": v, "pageInfo": page} for k, v in nodes.items()}}})


def _run(gh: owner_report.Gh, state: Path, sent: list[str], now: datetime = NOW) -> None:
    owner_report.run(gh, sent.append, state, now)


def test_blocked_is_sent_once_and_again_after_change_or_reblock(tmp_path: Path) -> None:
    state = tmp_path / "s.json"
    sent: list[str] = []
    gh = FakeGh(_issue(1, "status:blocked", body="- 소유자 조치: a <!here> → b"))
    _run(gh, state, sent)
    _run(gh, state, sent)
    assert sent == ["[조치 필요] #1 a &lt;!here&gt; → b https://example.test/1"]
    gh.open = [_issue(1, "status:blocked", body="소유자 조치: c → d")]
    _run(gh, state, sent)
    gh.open = []
    _run(gh, state, sent)
    gh.open = [_issue(1, "status:blocked", body="소유자 조치: c → d")]
    _run(gh, state, sent)
    assert len(sent) == 3


def test_outsider_comment_sets_neither_action_nor_eta(tmp_path: Path) -> None:
    early = NOW - timedelta(days=2)
    outsider = (_post("소유자 조치: x → y\nETA 09:00", early, "NONE"), _post("ETA 10:00", early, "CONTRIBUTOR"))
    sent: list[str] = []
    _run(FakeGh(_issue(2, "status:blocked", "status:in-progress", comments=outsider)), tmp_path / "s.json", sent)
    assert sent == ["[조치 필요] #2 title 2 조치 문구 미기재 https://example.test/2"]


def test_failed_send_is_retried(tmp_path: Path) -> None:
    state = tmp_path / "s.json"
    sent: list[str] = []
    gh = FakeGh(_issue(3, "status:blocked"))

    def fail(_text: str) -> None:
        raise OSError("down")

    with pytest.raises(OSError, match="down"):
        owner_report.run(gh, fail, state, NOW)
    _run(gh, state, sent)
    assert len(sent) == 1


def test_gh_failure_sends_nothing(tmp_path: Path) -> None:
    sent: list[str] = []

    def broken(_cmd: list[str]) -> str:
        raise OSError("HTTP 502")

    with pytest.raises(OSError, match="502"):
        _run(broken, tmp_path / "s.json", sent, NOW.replace(hour=10))
    assert sent == []


def test_daily_is_three_lines_once_a_day(tmp_path: Path) -> None:
    state = tmp_path / "s.json"
    sent: list[str] = []
    gh = FakeGh(*(_issue(n, "status:in-progress") for n in range(1, 6)))
    _run(gh, state, sent, NOW.replace(hour=8, minute=59))
    assert sent == []
    _run(gh, state, sent, NOW.replace(hour=9))
    _run(gh, state, sent, NOW.replace(hour=12))
    [text] = sent
    assert text.splitlines() == [
        "끝난 것 0건", "탤 님 필요 0건", "진행 중 5건: #1 title 1, #2 title 2, #3 title 3 외 2건",
    ]


def test_stale_starts_at_24_hours_and_reports_once(tmp_path: Path) -> None:
    state = tmp_path / "s.json"
    sent: list[str] = []
    gh = FakeGh(_issue(4, "status:in-progress", updated=NOW - timedelta(hours=24) + timedelta(seconds=1)))
    _run(gh, state, sent)
    assert sent == []
    _run(gh, state, sent, NOW + timedelta(seconds=1))
    _run(gh, state, sent, NOW + timedelta(seconds=2))
    assert len(sent) == 1


def test_two_passed_etas_report_once(tmp_path: Path) -> None:
    written = NOW - timedelta(hours=3)
    first = _post("ETA 06:00", written)
    second = _post("ETA 06:30 → 07:30\nETA 오차 09:00", written)
    state = tmp_path / "s.json"
    sent: list[str] = []
    gh = FakeGh(_issue(5, "status:in-progress", comments=(first,)))
    _run(gh, state, sent)
    assert sent == []
    gh.open = [_issue(5, "status:in-progress", comments=(first, second))]
    _run(gh, state, sent, NOW.replace(hour=7, minute=30))
    assert sent == []
    _run(gh, state, sent)
    _run(gh, state, sent)
    [text] = sent
    assert "마지막 ETA 01-10 07:30" in text


def test_finished_epic_is_silent_on_first_run_and_waits_for_sub_issues(tmp_path: Path) -> None:
    def epic(number: int) -> dict[str, Any]:
        return {**_issue(number, "epic"), "stateReason": "COMPLETED"}

    state = tmp_path / "s.json"
    sent: list[str] = []
    gh = FakeGh(epics=(epic(6),))
    _run(gh, state, sent)
    assert sent == []
    gh.epics = [epic(6), epic(7)]
    gh.sub_states = ["closed", "open"]
    _run(gh, state, sent)
    assert sent == []
    gh.sub_states = ["closed"]
    _run(gh, state, sent)
    _run(gh, state, sent)
    assert sent == ["[완료] #7 title 7 https://example.test/7"]


def test_outsider_pr_is_reported_without_its_title_or_url(tmp_path: Path) -> None:
    def pr(number: int, author: str) -> dict[str, Any]:
        item = _issue(number, updated=NOW - timedelta(days=2))
        return {**item, "author": {"login": "someone"}, "authorAssociation": author}

    sent: list[str] = []
    _run(FakeGh(prs=(pr(8, "CONTRIBUTOR"), pr(9, "MEMBER"))), tmp_path / "s.json", sent)
    assert sent == [
        ("[정체] PR #8 24시간 이상 갱신 없음\n"
         "[정체] PR #9 title 9 24시간 이상 갱신 없음 https://example.test/9"),
    ]
