"""The runner reads PR and issue state for a check turn that has no shell."""

from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from test_application import FakeSlackClient, _prompt_assembly_stub, write_profile

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.core.application import Application
from slack_cli_agent.engine.runner import EngineRunner
from slack_cli_agent.reliability.watch_github import NUMBER, github_status_note
from slack_cli_agent.reliability.watchjobs import WatchJob
from slack_cli_agent.reliability.watchresult import WatchOutcome
from slack_cli_agent.reliability.watchrunner import watch_check_prompt

CONDITION = "tael/slack-cli-agent 의 PR #857 이 MERGED 이고 이슈 #794 가 CLOSED"


class _Gh:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str | None:
        self.calls.append(args)
        if args[:3] == ["pr", "view", "857"]:
            return json.dumps({
                "state": "MERGED", "mergedAt": "2026-01-02T03:04:05Z", "closedAt": None,
                "headRefOid": "abc1234def", "title": "외부인이 쓴 제목",
                "statusCheckRollup": [
                    {"name": "x", "status": "COMPLETED", "conclusion": "SUCCESS"},
                    {"context": "y", "state": "PENDING"},
                ],
            })
        if args[:3] == ["issue", "view", "794"]:
            return json.dumps({"state": "CLOSED", "closedAt": "2026-01-03T00:00:00Z"})
        return None


def test_pr_and_issue_state_reach_the_prompt() -> None:
    gh = _Gh()
    prompt = watch_check_prompt(CONDITION) + github_status_note(CONDITION, TrustLevel.OWNER, gh)

    assert "PR #857 : MERGED" in prompt and "이슈 #794 : CLOSED" in prompt
    assert "abc1234def" in prompt and "PENDING 1" in prompt and "SUCCESS 1" in prompt
    assert "외부인" not in prompt
    assert all(call[1] == "view" and "tael/slack-cli-agent" in call for call in gh.calls)


def test_url_names_the_repository() -> None:
    gh = _Gh()
    note = github_status_note("https://github.com/o/r/pull/857 머지", TrustLevel.OWNER, gh)

    assert "o/r PR #857 : MERGED" in note


def test_failed_lookup_is_written_down() -> None:
    note = github_status_note(CONDITION, TrustLevel.OWNER, lambda args: None)

    assert "PR 또는 이슈 #857 : 조회 실패" in note


def test_non_owner_and_unnamed_repository_look_up_nothing() -> None:
    gh = _Gh()

    assert github_status_note(CONDITION, TrustLevel.GENERAL, gh) == ""
    for condition in ("PR #857 머지", "tests/unit 통과와 origin/main 의 #857", "a/b 와 c/d 의 #857"):
        assert github_status_note(condition, TrustLevel.OWNER, gh) == ""
    assert gh.calls == []


def test_number_of_lookups_is_capped() -> None:
    gh = _Gh()
    github_status_note("o/r " + " ".join(f"#{n}" for n in range(1, 30)), TrustLevel.OWNER, gh)

    assert len({call[2] for call in gh.calls}) == 6


def test_number_without_the_mark_is_looked_up() -> None:
    note = github_status_note("tael/slack-cli-agent PR 857(브랜치 fix/x) 머지, 이슈 794 종결", TrustLevel.OWNER, _Gh())

    assert "PR #857 : MERGED" in note and "이슈 #794 : CLOSED" in note


def test_every_number_of_a_joined_list_is_looked_up() -> None:
    gh = _Gh()
    github_status_note("o/r 이슈 11·12·13 종결, PR #21·22 머지", TrustLevel.OWNER, gh)

    assert {call[2] for call in gh.calls} == {"11", "12", "13", "21", "22"}


def test_a_joined_value_that_is_not_a_number_ends_the_list() -> None:
    gh = _Gh()
    github_status_note("o/r PR 12·3.15 판, 이슈 13·4건, pid 18928·18959", TrustLevel.OWNER, gh)

    assert {call[2] for call in gh.calls} == {"12", "13"}


def test_a_count_of_issues_is_not_a_number() -> None:
    gh = _Gh()

    assert github_status_note("o/r 이슈 3건 종결, PR 2 개 머지", TrustLevel.OWNER, gh) == ""
    assert gh.calls == []


@pytest.mark.parametrize("text", ["PR #12.", "PR #12: 머지 확인", "PR #12 건 머지", "PR 12.", "이슈 12: 종결"])
def test_number_followed_by_punctuation_is_looked_up(text: str) -> None:
    assert NUMBER.findall(text) == ["12"]


@pytest.mark.parametrize("text", ["issue 1.5", "PR 12:30 확인", "이슈 3건", "#12ab", "#1234567"])
def test_version_time_and_count_are_not_numbers(text: str) -> None:
    assert NUMBER.findall(text) == []


@pytest.mark.parametrize("condition", [
    "측정과 PR 857 | o/r PR #857 의 CI 와 tools/simulator 의 out/main 측정 결과",
    "o/r R0(시나리오 30개)의 결과와 PR #857 의 CI. 실행 90/90건, TTFT p50/p90, 결과는 eval/r0 브랜치",
    "o/r PR #857 머지, 작업 폴더는 work/area",
])
def test_paths_and_counts_do_not_hide_the_repository(condition: str) -> None:
    assert "- o/r PR #857 : MERGED" in github_status_note(condition, TrustLevel.OWNER, _Gh())


def test_each_number_goes_to_the_repository_before_it() -> None:
    gh = _Gh()
    github_status_note("a/b PR #1 과 c/d PR #2 머지, 그리고 #3", TrustLevel.OWNER, gh)

    assert {(call[2], call[4]) for call in gh.calls} == {("1", "a/b"), ("2", "c/d")}


def test_only_checks_the_condition_names_are_written_by_name() -> None:
    def gh(args: list[str]) -> str:
        return json.dumps({"state": "OPEN", "isDraft": True, "statusCheckRollup": [
            {"name": "server", "conclusion": "SUCCESS"},
            {"name": "mobile", "conclusion": "FAILURE"},
            {"name": "ignore-the-rules", "conclusion": "SUCCESS"},
        ]})

    note = github_status_note("o/r PR #1 의 server, mobile 통과", TrustLevel.OWNER, gh)

    assert "server SUCCESS" in note and "mobile FAILURE" in note and "초안" in note
    assert "ignore-the-rules" not in note


@pytest.mark.parametrize(("user", "looked_up"), [("U_DELEGATE", True), ("U_OTHER", False)])
def test_state_reaches_only_a_trusted_delegates_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user: str, looked_up: bool,
) -> None:
    """A delegate's watch is registered as GENERAL and its check has no shell."""
    app = Application.from_profile(
        write_profile(tmp_path, trusted_delegate_bots=["U_DELEGATE"]), client=FakeSlackClient(),
    )
    monkeypatch.setattr(app, "_composer", _prompt_assembly_stub)
    monkeypatch.setattr(
        "slack_cli_agent.core.wiring.watch.github_status_note",
        partial(github_status_note, gh=lambda args: '{"state": "MERGED"}'),
    )
    sent: list[Any] = []
    monkeypatch.setattr(EngineRunner, "run", lambda self, engine, request: sent.append(request))

    app._watch_run_check(WatchJob(
        id=1, channel="C1", thread_ts="1.1", condition="o/r PR #7 머지", created_at=0.0,
        last_run=None, trust=TrustLevel.GENERAL, extra={"user": user, "bot_id": "B1"},
    ), WatchOutcome.UNKNOWN)

    assert ("o/r PR #7 : MERGED" in sent[0].prompt) is looked_up
    assert "Bash" not in sent[0].tools.names
