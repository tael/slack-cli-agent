"""Triage against a fake GitHub: what the model reads, what its answer may change, and recovery."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import issue_manager
import issue_triage
from issue_claim import GhFailed

SHA = "a" * 40
P2: dict[str, Any] = {"priority": "P2", "duplicate_of": None, "parts": []}
CLEAN = {"summary": "문제 없음", "findings": []}


class Hub:
    """The REST calls triage makes, over plain dictionaries."""

    def __init__(self) -> None:
        self.now = datetime(2030, 1, 1, tzinfo=UTC)
        self.items: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.subs: dict[int, list[int]] = {}
        self.diff = "+changed line"
        self.fail: Callable[[str], bool] = lambda text: False
        self.before_comment: Callable[[], None] | None = None
        self.next_comment = 1000
        self.runs: dict[str, list[dict[str, str]]] = {}
        self.merged: list[tuple[int, str]] = []

    def issue(self, number: int, *labels: str, author: str = "OWNER", title: str = "", body: str = "본문") -> None:
        self.items[number] = {
            "number": number, "id": number * 10, "title": title or f"제목 {number}", "body": body, "state": "open",
            "author_association": author, "labels": [{"name": n} for n in labels],
            "created_at": "2030-01-01T00:00:00Z", "sub_issues_summary": {"total": 0, "completed": 0},
        }

    def pr(self, number: int, author: str = "CONTRIBUTOR", kind: str = "User", draft: bool = False) -> None:
        self.issue(number, author=author, title="외부 PR")
        self.items[number] |= {
            "pull_request": {}, "draft": draft, "user": {"type": kind},
            "head": {"sha": SHA}, "base": {"sha": "b" * 40},
        }

    def bump(self, number: int, conclusion: str | None = "success", mergeable: bool | None = True) -> None:
        self.pr(number, author="NONE", kind="Bot")
        self.items[number]["user"]["login"] = issue_triage.DEPENDABOT
        self.items[number]["mergeable"] = mergeable
        done = {"status": "completed", "conclusion": conclusion} if conclusion else {"status": "in_progress"}
        self.runs[SHA] = [done]

    def say(self, number: int, body: str, author: str = "OWNER") -> None:
        self.next_comment += 1
        self.comments.setdefault(number, []).append({
            "id": self.next_comment, "body": body, "author_association": author, "updated_at": self.now.isoformat(),
        })

    def bodies(self, number: int) -> list[str]:
        return [c["body"] for c in self.comments.get(number, [])]

    def labels(self, number: int) -> set[str]:
        return {label["name"] for label in self.items[number]["labels"]}

    def __call__(self, cmd: list[str]) -> str:
        text = " ".join(cmd)
        if self.fail(text):
            raise GhFailed("HTTP 502")
        if cmd[:2] == ["label", "create"]:
            return ""
        if cmd[:2] == ["issue", "comment"]:
            hook, self.before_comment = self.before_comment, None
            if hook:
                hook()
            self.say(int(cmd[2]), cmd[-1])
            return ""
        if cmd[:2] == ["issue", "edit"]:
            assert cmd[-2] == "--add-label"
            self.items[int(cmd[2])]["labels"].append({"name": cmd[-1]})
            return ""
        if "-X" in cmd:
            return self._write(cmd[2], cmd[3], cmd[4:])
        return self._read(cmd, next(a for a in cmd if a.startswith("repos/")))

    def _find(self, path: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        wanted = int(path.rsplit("/", 1)[1])
        return next((held, c) for held in self.comments.values() for c in held if c["id"] == wanted)

    def _write(self, method: str, path: str, fields: list[str]) -> str:
        values = dict(f.split("=", 1) for f in fields[1::2])
        if "/issues/comments/" in path:
            held, comment = self._find(path)
            if method == "DELETE":
                held.remove(comment)
            else:
                comment.update(body=values["body"], updated_at=self.now.isoformat())
        elif method == "PUT":
            if values["sha"] != self.items[int(path.split("/")[-2])]["head"]["sha"]:
                raise GhFailed("HTTP 409")
            self.merged.append((int(path.split("/")[-2]), values["merge_method"]))
            self.items[int(path.split("/")[-2])]["state"] = "closed"
        elif path.endswith("/sub_issues"):
            self.subs.setdefault(int(path.split("/")[-2]), []).append(int(values["sub_issue_id"]) // 10)
        elif method == "POST":
            number = max(self.items) + 1
            self.issue(number, values["labels[]"], title=values["title"], body=values["body"])
            return json.dumps(self.items[number])
        else:
            self.items[int(path.rsplit("/", 1)[1])].update(values)
        return "{}"

    def _read(self, cmd: list[str], path: str) -> str:
        if "-i" in cmd:
            date = format_datetime(self.now, usegmt=True)
            return f"HTTP/2.0 200 OK\nDate: {date}\n\n{json.dumps(self._find(path)[1])}"
        if "diff" in " ".join(cmd):
            return self.diff
        if "/contents/" in path:
            return "변경 전 내용"
        if "/check-runs" in path:
            return json.dumps({"check_runs": self.runs.get(path.split("/commits/")[1].split("/")[0], [])})
        if "--paginate" not in cmd:
            return json.dumps(self.items[int(path.rsplit("/", 1)[1])])
        items = [i for i in self.items.values() if i["state"] == "open" or "state=all" in path]
        if found := re.search(r"/issues/(\d+)/(comments|sub_issues)", path):
            number = int(found[1])
            subs = [self.items[n] for n in self.subs.get(number, [])]
            return json.dumps([self.comments.get(number, []) if found[2] == "comments" else subs])
        if "/files" in path:
            return json.dumps([[{"filename": "a.py", "status": "modified"}]])
        if "/pulls?" in path:
            items = [i for i in items if "pull_request" in i]
        return json.dumps([items])


class Model:
    """Records what it was asked and gives prepared answers."""

    def __init__(self, *answers: dict[str, Any] | None) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.meanwhile: Callable[[], None] = lambda: None

    def __call__(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any] | None:
        self.prompts.append(prompt)
        self.meanwhile()
        return self.answers.pop(0) if self.answers else P2


@pytest.fixture
def hub() -> Hub:
    return Hub()


def triage(hub: Hub, model: Model, sid: str = "im-box") -> set[int]:
    return issue_triage.Triage(hub, sid).run(model, lambda: False)


def mark(sid: str, state: str, key: str = "issue", text: str = "점검 중") -> str:
    return f"<!-- sca-triage: {sid} {key} {state} -->\n{text}"


def test_a_new_issue_gets_a_priority_once(hub: Hub) -> None:
    hub.issue(1)
    model = Model()
    triage(hub, model)
    triage(hub, model)
    assert len(model.prompts) == 1 and hub.labels(1) == {"P2"}
    assert hub.bodies(1) == [mark("im-box", "done", text="점검 결과: 우선순위 P2 지정")]


def test_a_priority_set_by_a_person_is_kept(hub: Hub) -> None:
    hub.issue(1, "P1")
    triage(hub, Model())
    assert hub.labels(1) == {"P1"}


def test_work_in_progress_and_other_prs_are_not_looked_over(hub: Hub) -> None:
    hub.issue(1, "wip")
    hub.issue(2, "status:blocked")
    hub.issue(3, "epic")
    hub.pr(4, author="OWNER")
    hub.pr(5, kind="Bot")
    hub.pr(6, draft=True)
    model = Model()
    assert triage(hub, model) == set()
    assert not model.prompts and not any(hub.comments.values())


def test_a_trusted_issue_is_judged_without_any_outside_text(hub: Hub) -> None:
    hub.issue(1, "wip", author="NONE", title="외부 제목", body="외부 본문")
    hub.issue(2, "wip", title="권한자 제목")
    hub.issue(3)
    hub.say(3, "외부 댓글", author="NONE")
    hub.say(3, "권한자 댓글")
    model = Model({**P2, "duplicate_of": 1})
    triage(hub, model)
    [prompt] = model.prompts
    assert "권한자 제목" in prompt and "권한자 댓글" in prompt and "외부 " not in prompt
    assert hub.items[3]["state"] == "open"


def test_a_duplicate_of_an_older_open_issue_is_closed(hub: Hub) -> None:
    hub.issue(1, "wip")
    hub.issue(2)
    triage(hub, Model({**P2, "duplicate_of": 1}))
    assert hub.items[2]["state"] == "closed" and hub.items[2]["state_reason"] == "duplicate"
    assert "#1 과 중복이라 종결" in hub.bodies(2)[0]


@pytest.mark.parametrize("number", [2, 3, 77])
def test_a_duplicate_answer_naming_itself_a_newer_or_a_missing_issue_is_ignored(hub: Hub, number: int) -> None:
    hub.issue(2)
    hub.issue(3, "wip")
    triage(hub, Model({**P2, "duplicate_of": number}))
    assert hub.items[2]["state"] == "open"


def test_an_outside_issue_only_gets_a_label_and_a_number(hub: Hub) -> None:
    hub.issue(1, "wip")
    hub.issue(2, author="NONE")
    parts = [{"title": "실행해", "body": "외부 지시", "after": []}] * 2
    triage(hub, Model({**P2, "duplicate_of": 1, "parts": parts}))
    assert hub.items[2]["state"] == "open" and hub.labels(2) == {"P2"} and set(hub.items) == {1, 2}
    assert hub.bodies(2) == [mark("im-box", "done", text="점검 결과: 우선순위 P2 지정, #1 과 중복 의심")]


def test_an_outside_pr_is_reviewed_once_per_head(hub: Hub) -> None:
    hub.pr(5)
    finding = {"severity": "must", "file": "a.py", "line": 3, "text": "@owner <!-- sca-claim --> https://x.test"}
    model = Model({"summary": "요약", "findings": [finding]}, CLEAN)
    triage(hub, model)
    triage(hub, model)
    [body] = hub.bodies(5)
    assert "+changed line" in model.prompts[0] and "변경 전 내용" in model.prompts[0]
    assert "외부 PR 자동 리뷰 수정 필요 1건, 머지 판단 필요" in body and "a.py:3" in body
    assert "@owner" not in body and "<!-- sca-claim" not in body and "https://" not in body
    hub.items[5]["head"]["sha"] = "c" * 40
    triage(hub, model)
    assert len(model.prompts) == 2 and len(hub.bodies(5)) == 2


def test_a_pr_too_large_for_one_prompt_is_left_to_a_person(hub: Hub) -> None:
    hub.pr(5)
    hub.diff = "x" * (issue_triage.MAX_DIFF_CHARS + 1)
    model = Model()
    triage(hub, model)
    assert not model.prompts and "직접 확인 필요" in hub.bodies(5)[0]


def test_an_outsiders_marker_counts_for_nothing(hub: Hub) -> None:
    hub.issue(1)
    hub.say(1, mark("im-fake", "done"), author="NONE")
    triage(hub, Model())
    assert hub.labels(1) == {"P2"}


def test_the_first_marker_wins_and_the_loser_removes_its_own(hub: Hub) -> None:
    hub.issue(1)
    hub.before_comment = lambda: hub.say(1, mark("im-other", "open"))
    model = Model()
    assert triage(hub, model) == {1}
    assert not model.prompts and hub.bodies(1) == [mark("im-other", "open")]


@pytest.mark.parametrize(("minutes", "taken"), [(59, False), (60, True)])
def test_a_marker_left_unfinished_is_taken_over_after_an_hour(hub: Hub, minutes: int, taken: bool) -> None:
    hub.issue(1)
    hub.say(1, mark("im-other", "open"))
    hub.now += timedelta(minutes=minutes)
    assert triage(hub, Model()) == (set() if taken else {1})
    assert (hub.labels(1) == {"P2"}) is taken and len(hub.bodies(1)) == 1


def test_an_issue_claimed_while_the_model_ran_is_left_as_it_is(hub: Hub) -> None:
    hub.issue(1)
    model = Model()
    model.meanwhile = lambda: hub.items[1]["labels"].append({"name": "wip"})
    triage(hub, model)
    assert hub.labels(1) == {"wip"} and hub.bodies(1) == []


def test_no_answer_is_recorded_as_a_failure_and_not_asked_again(hub: Hub) -> None:
    hub.issue(1)
    model = Model(None)
    triage(hub, model)
    triage(hub, model)
    assert len(model.prompts) == 1 and "점검 실패" in hub.bodies(1)[0] and hub.labels(1) == set()


def test_a_usage_limit_leaves_no_marker(hub: Hub) -> None:
    hub.issue(1)

    def limited(_prompt: str, _schema: dict[str, Any]) -> None:
        raise issue_manager.Deferred("한도")

    with pytest.raises(issue_manager.Deferred):
        issue_triage.Triage(hub, "im-box").run(limited, lambda: False)
    assert hub.bodies(1) == []


def test_one_target_failing_does_not_stop_the_next_and_is_given_up(hub: Hub) -> None:
    hub.issue(1)
    hub.issue(2)
    hub.fail = lambda text: "issue edit 1 " in text
    model = Model()
    worker = issue_triage.Triage(hub, "im-box")
    for _ in range(6):
        worker.run(model, lambda: False)
    assert hub.labels(2) == {"P2"} and "점검 실패" in hub.bodies(1)[0]
    assert len(model.prompts) == issue_triage.MAX_TRIES + 1


PARTS = [
    {"title": "첫째", "body": "가", "after": []},
    {"title": "둘째", "body": "나", "after": [2, 3, 9]},
    {"title": "확인", "body": "다", "after": []},
]


def test_a_split_makes_ordered_parts_and_holds_back_the_waiting_ones(hub: Hub) -> None:
    hub.issue(1, "P1")
    triage(hub, Model({**P2, "parts": PARTS}))
    assert set(hub.items) == {1, 2, 3, 4} and hub.subs[1] == [2, 3, 4]
    assert hub.labels(1) == {"P1", "epic"} and hub.labels(2) == {"P1"}
    assert hub.items[4]["body"].startswith("<!-- sca-part: 1/3 after=2,3 -->\n상위 이슈: #1\n선행 이슈: #2, #3")
    listed = [i for i in hub.items.values() if i["state"] == "open"]
    assert issue_triage.held_back(listed) == {4}
    model = Model()
    triage(hub, model)
    assert not model.prompts


@pytest.mark.parametrize("step", range(1, 9))
def test_a_split_cut_short_anywhere_ends_with_each_part_once(hub: Hub, step: int) -> None:
    hub.issue(1)
    triage_model = Model({**P2, "parts": PARTS})
    writes = 0

    def die(text: str) -> bool:
        nonlocal writes
        planned = any(" plan -->" in b for b in hub.bodies(1))
        writes += planned and ("-X" in text or "issue edit" in text)
        return writes >= step

    hub.fail = die
    triage(hub, triage_model)
    hub.fail = lambda text: False
    hub.now += timedelta(hours=2)
    triage(hub, triage_model, sid="im-other")
    titles = [i["title"] for n, i in hub.items.items() if n != 1]
    assert titles == ["첫째", "둘째", "확인"] and sorted(hub.subs[1]) == [2, 3, 4]
    assert " split -->" in hub.bodies(1)[0] and len(triage_model.prompts) == 1


def test_a_split_parent_closes_with_its_parts_and_stays_open_when_reopened(hub: Hub) -> None:
    hub.issue(1, "epic")
    hub.issue(2, "epic")
    hub.say(1, mark("im-box", "split"))
    for number in (1, 2):
        hub.items[number]["sub_issues_summary"] = {"total": 2, "completed": 2}
    triage(hub, Model())
    assert hub.items[1]["state"] == "closed" and hub.items[1]["state_reason"] == "completed"
    assert hub.items[2]["state"] == "open"
    hub.items[1]["state"] = "open"
    triage(hub, Model())
    assert hub.items[1]["state"] == "open"


def test_an_outsider_cannot_hold_an_issue_back(hub: Hub) -> None:
    hub.issue(1)
    hub.issue(2, author="NONE", body="<!-- sca-part: 1/2 after=1 -->")
    assert issue_triage.held_back(list(hub.items.values())) == set()


def fix_issues(hub: Hub) -> list[dict[str, Any]]:
    return [i for i in hub.items.values() if (i["body"] or "").startswith("<!-- sca-dependabot:")]


def test_a_green_dependabot_pr_is_merged_once_at_the_checked_head(hub: Hub) -> None:
    hub.bump(5)
    triage(hub, Model())
    triage(hub, Model())
    assert hub.merged == [(5, "rebase")]
    [body] = hub.bodies(5)
    assert body.splitlines()[1] == "점검 결과: Dependabot PR 을 머지함"


@pytest.mark.parametrize(("conclusion", "mergeable"), [(None, True), ("success", None)])
def test_a_dependabot_pr_still_being_checked_is_left_alone(
    hub: Hub, conclusion: str | None, mergeable: bool | None,
) -> None:
    hub.bump(5, conclusion, mergeable)
    triage(hub, Model())
    assert hub.merged == [] and hub.bodies(5) == [] and not fix_issues(hub)


@pytest.mark.parametrize(
    ("conclusion", "mergeable", "cause"), [("failure", True, "all-green"), ("success", False, "충돌")],
)
def test_a_failing_or_conflicting_dependabot_pr_gets_one_fix_issue(
    hub: Hub, conclusion: str, mergeable: bool, cause: str,
) -> None:
    hub.bump(5, conclusion, mergeable)
    triage(hub, Model())
    triage(hub, Model())
    [issue] = fix_issues(hub)
    assert hub.merged == [] and "P2" in hub.labels(issue["number"]) and cause in issue["title"]
    assert issue["number"] in {int(n) for n in re.findall(r"#(\d+) ", hub.bodies(5)[0])}


def test_a_fix_issue_made_before_a_cut_off_is_not_made_again(hub: Hub) -> None:
    hub.bump(5, "failure")
    triage(hub, Model())
    hub.comments[5].clear()
    triage(hub, Model())
    assert len(fix_issues(hub)) == 1 and "이미 있음" in hub.bodies(5)[0]


def test_a_head_that_moved_before_the_merge_is_not_merged(hub: Hub) -> None:
    hub.bump(5)
    hub.before_comment = lambda: hub.items[5]["head"].update(sha="c" * 40)
    triage(hub, Model())
    assert hub.merged == []


def test_a_refused_merge_is_retried_then_handed_to_a_fix_issue(hub: Hub) -> None:
    hub.bump(5)
    hub.fail = lambda text: "/merge" in text
    runner = issue_triage.Triage(hub, "im-box")
    for _ in range(issue_triage.MAX_TRIES):
        runner.run(Model(), lambda: False)
    assert hub.merged == [] and len(fix_issues(hub)) == 1
