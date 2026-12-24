"""The bridge turns bus requests into GitHub issues once, without publishing anything the message said."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent_bus_issue_bridge as bridge
import owner_report
import project_mirror
from fake_gh import FakeGh, GhError

from slack_cli_agent.core.timezones import KST


@pytest.fixture(autouse=True)
def _bot_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(owner_report.BOT_ENV, "testbot")


REQUEST = "100.000001 tester -> claude-code-sca: 위임 작업을 남겨라 상세 설명"
CITING = "100.000002 tester -> claude-code-sca: #12 진행 부탁"
OWN = "100.000003 claude-code-sca -> tester: 처리 완료"
PREFIXED = "100.000004 tester -> claude-code-sca: [sca-sprint] 진행 보고"
OTHER = "100.000005 tester -> someone-else: 다른 수신자"
NO_TAG = "100.000006 U123: 태그 없는 글"
MULTI = "100.000007 tester -> claude-code, claude-code-sca: 둘에게 보낸 요청"


def _run(
    text: str, gh: FakeGh, state: Path, *, dry_run: bool = False, legacy: Path | None = None,
) -> list[str]:
    return bridge.run_bridge(text, gh, state, dry_run=dry_run, legacy_state=legacy)


def test_new_request_creates_one_issue(tmp_path: Path) -> None:
    gh = FakeGh()
    _run(REQUEST, gh, tmp_path / "s.json")
    [cmd] = gh.writes
    assert cmd[1] == "create"
    assert cmd[cmd.index("--title") + 1] == "agent-bus 요청 100.000001"
    assert "agent-bus ts=100.000001" in cmd[cmd.index("--body") + 1].splitlines()
    assert cmd[cmd.index("--label") + 1] == "status:triage,P1"


def test_new_issue_follows_the_registration_rule(tmp_path: Path) -> None:
    gh = FakeGh()
    _run(REQUEST, gh, tmp_path / "s.json")
    [cmd] = gh.writes
    _, *sections = cmd[cmd.index("--body") + 1].split("## ")
    filled = {head: text.strip() for head, _, text in (part.partition("\n") for part in sections)}
    assert list(filled)[:3] == ["목적", "성공 기준 (DoD)", "예상 범위"]
    assert all(filled.values())
    assert "- [ ] " in filled["성공 기준 (DoD)"]


@pytest.mark.parametrize("cited", ["", "#12 ", "sca-ab12 "])
def test_nothing_from_the_message_reaches_gh(tmp_path: Path, cited: str) -> None:
    gh = FakeGh()
    gh.add(12, "열린 이슈")
    line = (f"100.000001 SENDERNAME -> claude-code-sca, RECIPIENT: {cited}SECRETBODY /srv/LOGPATH "
            "CHANNELSECRETID USERSECRETID 0f8e-SESSION https://x.slack.com/archives/CHANNELSECRETID")
    _run(line, gh, tmp_path / "s.json")
    sent = " ".join(arg for call in gh.calls for arg in call)
    assert gh.writes
    for leaked in ("SENDERNAME", "RECIPIENT", "SECRETBODY", "LOGPATH", "SECRETID", "SESSION", "slack.com", "sca-ab12"):
        assert leaked not in sent


def test_rerun_creates_no_duplicate(tmp_path: Path) -> None:
    gh = FakeGh()
    state = tmp_path / "s.json"
    _run(REQUEST, gh, state)
    assert _run(REQUEST, gh, state) == []
    assert len(gh.writes) == 1
    assert json.loads(state.read_text())["100.000001"] == "901"


@pytest.mark.parametrize("state_name", ["OPEN", "CLOSED"])
def test_lost_state_finds_the_existing_issue(tmp_path: Path, state_name: str) -> None:
    gh = FakeGh()
    gh.add(40, "agent-bus 요청 100.000001", state=state_name)
    lines = _run(REQUEST, gh, tmp_path / "s.json")
    assert gh.writes == []
    assert lines[0].startswith("[기록됨]")


def test_cited_issue_gets_one_comment(tmp_path: Path) -> None:
    gh = FakeGh()
    gh.add(12, "닫힌 이슈", state="CLOSED")
    _run(CITING, gh, tmp_path / "s.json")
    _run(CITING, gh, tmp_path / "lost.json")
    assert [c[1:3] for c in gh.writes] == [["comment", "12"]]


def test_a_number_that_is_not_an_issue_creates_a_new_one(tmp_path: Path) -> None:
    gh = FakeGh()
    _run(CITING, gh, tmp_path / "s.json")
    assert [c[1] for c in gh.writes] == ["create"]


def test_messages_handled_by_the_old_bridge_are_skipped(tmp_path: Path) -> None:
    gh = FakeGh()
    legacy = tmp_path / "old.json"
    legacy.write_text(json.dumps({"100.000001": "old-id"}))
    assert _run(REQUEST, gh, tmp_path / "s.json", legacy=legacy) == []
    assert gh.calls == []


def test_reports_and_other_recipients_are_ignored(tmp_path: Path) -> None:
    gh = FakeGh()
    _run("\n".join([OWN, PREFIXED, OTHER, NO_TAG, "garbage"]), gh, tmp_path / "s.json")
    assert gh.calls == []


def test_multiple_recipients_including_target_is_handled(tmp_path: Path) -> None:
    gh = FakeGh()
    _run(MULTI, gh, tmp_path / "s.json")
    assert len(gh.writes) == 1


def test_dry_run_changes_nothing_and_prints_no_message_text(tmp_path: Path) -> None:
    gh = FakeGh()
    state = tmp_path / "s.json"
    lines = _run(REQUEST, gh, state, dry_run=True)
    assert gh.calls == []
    assert not state.exists()
    assert lines == ["[예행] 100.000001 새 이슈"]


@pytest.mark.parametrize("fail_on", ["issue list", "issue create"])
def test_failed_gh_call_is_reported_and_retried(tmp_path: Path, fail_on: str) -> None:
    state = tmp_path / "s.json"
    lines = _run(REQUEST, FakeGh(fail_on=fail_on), state)
    assert lines[0].startswith("[실패]")
    assert "HTTP 502" in lines[0]
    ok = FakeGh()
    _run(REQUEST, ok, state)
    assert len(ok.writes) == 1


def test_main_runs_only_bus_and_gh_and_fails_when_gh_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    programs: list[str] = []

    def fake(cmd: list[str]) -> str:
        programs.append(Path(cmd[0]).name)
        if cmd[0] == "gh":
            raise GhError("HTTP 401")
        return REQUEST

    reported: list[str] = []
    monkeypatch.setattr(bridge, "subprocess_runner", fake)

    def report(repo: str) -> int:
        reported.append(repo)
        return 0

    monkeypatch.setattr(owner_report, "report", report)
    monkeypatch.setattr(project_mirror, "report", report)
    argv = [
        "--state", str(tmp_path / "s.json"), "--legacy-state", str(tmp_path / "old.json"),
        "--pr-state", str(tmp_path / "pr.json"),
    ]
    assert bridge.main(argv) == 1
    assert programs == ["agent-bus", "gh", "gh"]
    assert reported == [bridge.GH_REPO] * 2


NOW = datetime(2030, 1, 2, 12, 0, tzinfo=KST)


def _pr(number: int = 7, **over: Any) -> dict[str, Any]:
    return {
        "number": number, "state": "MERGED", "mergedAt": (NOW - timedelta(hours=1)).isoformat(),
        "isDraft": False, "author": {"login": "tael"}, "body": "요약\r\n스레드: 100.000001\r\n",
        "headRefOid": "sha1", "autoMergeRequest": None, "statusCheckRollup": [], **over,
    }


def _open_pr(sha: str = "sha1", conclusion: str = "SUCCESS", **over: Any) -> dict[str, Any]:
    checks = [
        {"name": "all-green", "status": "COMPLETED", "conclusion": "FAILURE", "startedAt": "2030-01-01T00:00:00Z"},
        {"name": "all-green", "status": "COMPLETED", "conclusion": conclusion, "startedAt": "2030-01-02T00:00:00Z"},
    ]
    return _pr(state="OPEN", mergedAt=None, headRefOid=sha, statusCheckRollup=checks, **over)


def _events(
    prs: list[dict[str, Any]], state: Path, sent: list[list[str]], *, fail: bool = False, dry_run: bool = False,
) -> list[str]:
    def send(cmd: list[str]) -> str:
        if fail:
            raise GhError("ratelimited")
        sent.append(cmd)
        return ""

    return bridge.run_pr_events(
        lambda cmd: json.dumps(prs), send, state, repo="tael/repo", now=NOW, dry_run=dry_run,
        mention=lambda: "<@BOT>",
    )


def test_merged_pr_wakes_its_thread_once(tmp_path: Path) -> None:
    sent: list[list[str]] = []
    _events([_pr()], tmp_path / "pr.json", sent)
    _events([_pr()], tmp_path / "pr.json", sent)
    [cmd] = sent
    assert cmd[1] == "send"
    assert cmd[cmd.index("--from") + 1] == "sca-bridge"
    assert cmd[cmd.index("--thread") + 1] == "100.000001"
    text = cmd[cmd.index("--msg") + 1]
    assert text.startswith("<@BOT> PR #7 머지됨.")
    assert "소유자 승인이 아님" in text
    assert "요약" not in text


@pytest.mark.parametrize("over", [
    {"author": {"login": "stranger"}},
    {"body": "본문만"},
    {"body": "스레드: 1.1\n스레드: 2.2"},
    {"mergedAt": (NOW - timedelta(hours=25)).isoformat()},
])
def test_pr_outside_the_rules_is_ignored(tmp_path: Path, over: dict[str, Any]) -> None:
    sent: list[list[str]] = []
    assert _events([_pr(**over)], tmp_path / "pr.json", sent) == []
    assert sent == []


def test_ci_pass_is_sent_again_for_a_new_head(tmp_path: Path) -> None:
    sent: list[list[str]] = []
    state = tmp_path / "pr.json"
    _events([_open_pr()], state, sent)
    _events([_open_pr()], state, sent)
    _events([_open_pr("sha2", isDraft=True)], state, sent)
    _events([_open_pr("sha3", conclusion="FAILURE")], state, sent)
    first, second = [c[c.index("--msg") + 1] for c in sent]
    assert "CI 통과, auto-merge 미설정." in first
    assert "CI 통과, Draft 상태." in second


def test_failed_send_is_reported_and_retried(tmp_path: Path) -> None:
    sent: list[list[str]] = []
    state = tmp_path / "pr.json"
    [line] = _events([_pr()], state, sent, fail=True)
    assert line.startswith("[실패] PR #7")
    assert "ratelimited" in line
    assert not state.exists()
    _events([_pr()], state, sent)
    assert len(sent) == 1


def test_pr_dry_run_sends_and_records_nothing(tmp_path: Path) -> None:
    sent: list[list[str]] = []
    state = tmp_path / "pr.json"
    assert _events([_pr()], state, sent, dry_run=True) == ["[예행] PR #7 머지됨 → 100.000001"]
    assert sent == []
    assert not state.exists()


def test_sca_dev_thread_is_woken_in_that_channel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(owner_report, "channel_id", lambda name: f"ID-{name}")
    sent: list[list[str]] = []
    _events([_pr(body="스레드: sca-dev/100.000002")], tmp_path / "pr.json", sent)
    _events([_pr(8, body="스레드: admin/100.000003")], tmp_path / "pr.json", sent)
    [cmd] = sent
    assert cmd[cmd.index("--channel") + 1] == "ID-sca-dev"
    assert cmd[cmd.index("--thread") + 1] == "100.000002"


def test_unknown_sca_dev_channel_sends_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(name: str) -> str:
        raise ValueError("채널을 찾지 못했다")

    monkeypatch.setattr(owner_report, "channel_id", missing)
    sent: list[list[str]] = []
    [line] = _events([_pr(body="스레드: sca-dev/100.000002")], tmp_path / "pr.json", sent)
    assert line.startswith("[실패]")
    assert sent == []


def _review(ident: str, author: str = "MEMBER", age: int = 1) -> dict[str, Any]:
    return {
        "id": ident, "authorAssociation": author, "body": "REVIEWBODY",
        "submittedAt": (NOW - timedelta(hours=age)).isoformat(),
    }


def test_new_trusted_review_wakes_once_alongside_ci(tmp_path: Path) -> None:
    sent: list[list[str]] = []
    reviews = [_review("R1"), _review("R2", author="NONE"), _review("R3", age=25)]
    state = tmp_path / "pr.json"
    _events([_open_pr(reviews=reviews)], state, sent)
    _events([_open_pr(reviews=reviews)], state, sent)
    texts = [c[c.index("--msg") + 1] for c in sent]
    assert len(texts) == 2
    assert "CI 통과" in texts[0]
    assert "PR #7 새 리뷰." in texts[1]
    assert "REVIEWBODY" not in " ".join(texts)


def test_without_a_bot_name_the_bridge_says_which_variable_to_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(owner_report.BOT_ENV)
    with pytest.raises(SystemExit, match=owner_report.BOT_ENV):
        bridge.agent_bus()
