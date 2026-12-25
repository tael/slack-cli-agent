"""The owner gets exceptions once, a daily summary, and nothing when GitHub cannot be read."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import issue_stall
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
                 prs: tuple[dict[str, Any], ...] = (), closed: tuple[dict[str, Any], ...] = (),
                 merged: tuple[dict[str, Any], ...] = ()) -> None:
        self.open = list(open_issues)
        self.epics = list(epics)
        self.prs = list(prs)
        self.closed = list(closed)
        self.merged = list(merged)
        self.sub_states = ["closed"]
        self.comments: list[dict[str, Any]] = []

    def __call__(self, cmd: list[str]) -> str:
        if "/issues/comments?" in cmd[-1]:
            return json.dumps([self.comments])
        if "graphql" not in cmd:
            return json.dumps([{"state": s} for s in self.sub_states])
        nodes = {"open": self.open, "prs": self.prs, "closed": self.closed, "epics": self.epics}
        page = {"hasNextPage": False, "endCursor": None}
        repository = {k: {"nodes": v, "pageInfo": page} for k, v in nodes.items()}
        merged = {"issueCount": len(self.merged), "nodes": self.merged[:3]}
        return json.dumps({"data": {"repository": repository, "merged": merged}})


def _run(gh: owner_report.Gh, state: Path, sent: list[str], now: datetime = NOW) -> None:
    owner_report.run(gh, sent.append, sent.append, state, now)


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
    _run(FakeGh(_issue(2, "status:blocked", "wip", comments=outsider)), tmp_path / "s.json", sent)
    assert sent == ["[조치 필요] #2 title 2 조치 문구 미기재 https://example.test/2"]


def test_failed_send_is_retried(tmp_path: Path) -> None:
    state = tmp_path / "s.json"
    sent: list[str] = []
    gh = FakeGh(_issue(3, "status:blocked"))

    def fail(_text: str) -> None:
        raise OSError("down")

    with pytest.raises(OSError, match="down"):
        owner_report.run(gh, fail, fail, state, NOW)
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
    gh = FakeGh(*(_issue(n, "wip") for n in range(1, 6)))
    _run(gh, state, sent, NOW.replace(hour=8, minute=59))
    assert sent == []
    _run(gh, state, sent, NOW.replace(hour=9))
    _run(gh, state, sent, NOW.replace(hour=12))
    [text] = [t for t in sent if t.startswith("끝난 것")]
    assert text.splitlines() == [
        "끝난 것 이슈 0건 · PR 0건",
        "진행 중 5건: " + ", ".join(
            f"<https://example.test/{n}|#{n} title {n}> (ETA 미기재)" for n in range(1, 6)
        ),
        "탤 님 필요 0건",
    ]


def test_stale_starts_at_24_hours_and_reports_once(tmp_path: Path) -> None:
    state = tmp_path / "s.json"
    sent: list[str] = []
    gh = FakeGh(_issue(4, "wip", updated=NOW - timedelta(hours=24) + timedelta(seconds=1)))
    _run(gh, state, sent)
    assert not any("[정체]" in text for text in sent)
    _run(gh, state, sent, NOW + timedelta(seconds=1))
    _run(gh, state, sent, NOW + timedelta(seconds=2))
    assert sum("[정체]" in text for text in sent) == 1


def test_two_passed_etas_report_once(tmp_path: Path) -> None:
    written = NOW - timedelta(hours=3)
    first = _post("ETA 06:00", written)
    second = _post("ETA 06:30 → 07:30\nETA 오차 09:00", written)
    state = tmp_path / "s.json"
    sent: list[str] = []
    gh = FakeGh(_issue(5, "wip", comments=(first,)))
    _run(gh, state, sent)
    assert sent == []
    gh.open = [_issue(5, "wip", comments=(first, second))]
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


def test_daily_lists_done_work_eta_and_owner_action_in_the_channel(tmp_path: Path) -> None:
    now = NOW.replace(hour=9)

    def done(number: int) -> dict[str, Any]:
        return {**_issue(number), "stateReason": "COMPLETED", "closedAt": (now - timedelta(hours=1)).isoformat()}

    outsider = {**_issue(30), "authorAssociation": "NONE"}
    gh = FakeGh(
        _issue(1, "wip", comments=(_post("ETA 11:30"),)),
        _issue(2, "status:blocked", body="소유자 조치: a → b"),
        closed=tuple(done(n) for n in range(10, 14)),
        merged=({**_issue(20), "title": "x|<!here>"}, outsider, _issue(21), _issue(22), _issue(23)),
    )
    dm: list[str] = []
    channel: list[str] = []
    owner_report.run(gh, dm.append, channel.append, tmp_path / "s.json", now)
    assert len(dm) == 1
    [text] = channel
    done_line, working, needed = text.splitlines()
    assert done_line.startswith("끝난 것 이슈 4건: <https://example.test/10|#10 title 10>")
    assert "외 1건 · PR 5건: <https://example.test/20|#20 x｜&lt;!here&gt;>, #30, " in done_line
    assert done_line.endswith("외 2건")
    assert working == "진행 중 1건: <https://example.test/1|#1 title 1> (ETA 11:30)"
    assert needed == "탤 님 필요 1건: <https://example.test/2|#2 title 2> → a → b"


@pytest.mark.parametrize("broken", ["dm", "channel"])
def test_one_failed_destination_is_retried_alone(tmp_path: Path, broken: str) -> None:
    gh = FakeGh(_issue(1, "status:blocked"), _issue(2, "wip", updated=NOW - timedelta(days=2)))
    state = tmp_path / "s.json"
    got: dict[str, list[str]] = {"dm": [], "channel": []}

    def fail(_text: str) -> None:
        raise OSError("down")

    sends = {name: texts.append for name, texts in got.items()}
    with pytest.raises(OSError, match="down"):
        send_dm = fail if broken == "dm" else sends["dm"]
        owner_report.run(gh, send_dm, fail if broken == "channel" else sends["channel"], state, NOW)
    owner_report.run(gh, sends["dm"], sends["channel"], state, NOW)
    [urgent] = got["dm"]
    [rest] = got["channel"]
    assert urgent.startswith("[조치 필요] #1")
    assert rest.startswith("[정체] #2")


def _idle(number: int = 40, *names: str, age: timedelta = timedelta(hours=2)) -> dict[str, Any]:
    return _issue(number, "wip", *names, updated=NOW - age)


def _linked_pr(body: str = "", title: str = "t", login: str = "tael") -> dict[str, Any]:
    return {**_issue(99, body=body), "title": title, "author": {"login": login}}


def test_idle_starts_at_2_hours_and_repeats_only_after_an_update(tmp_path: Path) -> None:
    state = tmp_path / "s.json"
    state.write_text('{"blocked": {}, "stale": {}, "eta": {}, "epics": []}', encoding="utf-8")
    sent: list[str] = []
    gh = FakeGh(_idle(age=timedelta(hours=2, seconds=-1)))
    _run(gh, state, sent)
    assert sent == []
    _run(gh, state, sent, NOW + timedelta(seconds=1))
    _run(gh, state, sent, NOW + timedelta(seconds=2))
    assert sent == ["[멈춤 의심] #40 title 40 2시간 이상 갱신 없음, 열린 PR 없음 https://example.test/40"]
    gh.open = [_issue(40, "wip", updated=NOW)]
    _run(gh, state, sent, NOW + timedelta(hours=2))
    assert sum(text.startswith("[멈춤 의심]") for text in sent) == 2


@pytest.mark.parametrize(("pr", "count"), [
    (_linked_pr("Refs #78"), 0),
    (_linked_pr(title="fix (#78)"), 0),
    (_linked_pr("#78에 대한 수정"), 0),
    (_linked_pr("Refs #785, #7"), 1),
    (_linked_pr("Bumps x (#78)", login="dependabot[bot]"), 1),
])
def test_idle_is_silent_while_an_open_pr_names_the_issue(tmp_path: Path, pr: dict[str, Any], count: int) -> None:
    sent: list[str] = []
    _run(FakeGh(_idle(78), prs=(pr,)), tmp_path / "s.json", sent)
    assert len(sent) == count


@pytest.mark.parametrize("name", ["epic", "status:blocked"])
def test_idle_skips_epic_and_blocked(tmp_path: Path, name: str) -> None:
    sent: list[str] = []
    _run(FakeGh(_idle(41, name)), tmp_path / "s.json", sent)
    assert not any("[멈춤 의심]" in text for text in sent)


def test_idle_gives_way_to_stale_at_24_hours(tmp_path: Path) -> None:
    sent: list[str] = []
    _run(FakeGh(_idle(age=timedelta(hours=24))), tmp_path / "s.json", sent)
    assert sent == ["[정체] #40 title 40 24시간 이상 갱신 없음 https://example.test/40"]


def test_failed_idle_send_is_retried(tmp_path: Path) -> None:
    state = tmp_path / "s.json"
    sent: list[str] = []

    def fail(_text: str) -> None:
        raise OSError("down")

    with pytest.raises(OSError, match="down"):
        owner_report.run(FakeGh(_idle()), fail, fail, state, NOW)
    _run(FakeGh(_idle()), state, sent)
    assert len(sent) == 1


def _mark(number: int, line: str, key: str = "issue", state: str = "done", author: str = "OWNER") -> dict[str, Any]:
    return {
        "id": 500 + number, "author_association": author, "issue_url": f"https://api.example.test/issues/{number}",
        "body": f"<!-- sca-triage: im-box {key} {state} -->\n{line}\n\n모델이 쓴 글",
    }


def test_triage_results_go_to_the_channel_once_even_for_closed_issues(tmp_path: Path) -> None:
    gh = FakeGh(_issue(1))
    gh.comments = [
        _mark(1, "점검 결과: 우선순위 P2 지정"), _mark(2, "점검 결과: #1 과 중복이라 종결"),
        _mark(3, "점검 결과: 외부 PR 자동 리뷰 확인 필요 1건, 머지 판단 필요", key="a" * 40),
        _mark(4, "점검 중", state="open"), _mark(5, "점검 결과: 가짜", author="NONE"),
    ]
    sent: list[str] = []
    _run(gh, tmp_path / "s.json", sent)
    _run(gh, tmp_path / "s.json", sent, NOW + timedelta(minutes=5))
    assert [text.splitlines() for text in sent] == [[
        "[점검] #1 title 1 우선순위 P2 지정 https://example.test/1",
        "[점검] #2 #1 과 중복이라 종결",
        "[점검] PR #3 외부 PR 자동 리뷰 확인 필요 1건, 머지 판단 필요",
    ]]


def test_failed_triage_send_is_retried(tmp_path: Path) -> None:
    gh = FakeGh()
    gh.comments = [_mark(1, "점검 결과: 우선순위 P2 지정")]

    def fail(_text: str) -> None:
        raise OSError("down")

    with pytest.raises(OSError, match="down"):
        owner_report.run(gh, fail, fail, tmp_path / "s.json", NOW)
    sent: list[str] = []
    _run(gh, tmp_path / "s.json", sent)
    assert sent == ["[점검] #1 우선순위 P2 지정"]


def test_a_stall_and_its_end_are_each_reported_once(tmp_path: Path) -> None:
    def stall(comment_id: int, body: str, author: str = "OWNER") -> dict[str, Any]:
        return {**_mark(1, "", author=author), "id": comment_id, "body": body}

    first = issue_stall.comment("im-box", "status:blocked", [])
    again = issue_stall.comment("im-box", "status:blocked", [{"body": first}])
    end = f"{issue_stall.END_MARK}im-box -->\n{owner_report.STALL_END_RESULT}이슈를 종결했다"
    gh = FakeGh(_issue(1))
    gh.comments = [stall(1, first), stall(2, again), stall(3, first, "NONE")]
    sent: list[str] = []
    _run(gh, tmp_path / "s.json", sent)
    gh.comments.append(stall(4, end))
    for minutes in (5, 10):
        _run(gh, tmp_path / "s.json", sent, NOW + timedelta(minutes=minutes))
    assert sent == [
        "[정지] #1 title 1 status:blocked https://example.test/1",
        "[정지 해소] #1 title 1 이슈를 종결했다 https://example.test/1",
    ]
