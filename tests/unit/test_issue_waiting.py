"""Following who waits on whom, down to the issues at the front."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

from issue_waiting import STALL_SEC, Verdict, Wait, epic_wait, settle, stalls, track


def test_a_wait_without_blockers_keeps_its_own_judgement() -> None:
    verdicts = settle({1: Wait("진행 중", ends=True), 2: Wait("status:blocked", ends=False)})
    assert verdicts == {1: Verdict(True, (1,), ()), 2: Verdict(False, (2,), ())}


def test_a_chain_is_followed_to_the_issue_at_the_front() -> None:
    waits = {1: Wait("status:blocked", ends=False), 2: Wait("선행", blockers=(1,)), 3: Wait("선행", blockers=(2,))}
    assert settle(waits)[3] == Verdict(False, (1,), ())


def test_every_blocker_has_to_end() -> None:
    waits = {1: Wait("진행 중", ends=True), 2: Wait("막힘"), 3: Wait("선행", blockers=(1, 2))}
    assert settle(waits)[3] == Verdict(False, (1, 2), ())


def test_one_ending_blocker_is_enough_for_a_free_slot() -> None:
    waits = {1: Wait("진행 중", ends=True), 2: Wait("막힘"), 3: Wait("상한", blockers=(1, 2), any_one=True)}
    assert settle(waits)[3] == Verdict(True, (1,), ())


def test_issues_that_wait_on_each_other_never_end() -> None:
    waits = {1: Wait("하위", blockers=(2,)), 2: Wait("선행", blockers=(1,)), 3: Wait("선행", blockers=(2,))}
    verdicts = settle(waits)
    assert verdicts[1] == Verdict(False, (), (1, 2))
    assert verdicts[3] == Verdict(False, (), (2, 1))


def test_a_blocker_that_is_not_open_is_ignored() -> None:
    assert settle({2: Wait("선행", ends=True, blockers=(1,))})[2] == Verdict(True, (2,), ())


def stalled(waits: dict[int, Wait], idle: float = 0) -> set[int]:
    return set(stalls(waits, settle(waits), dict.fromkeys(waits, 0.0), idle))


def test_only_the_issue_at_the_front_of_a_dead_wait_is_a_stall() -> None:
    assert stalled({1: Wait("막힘"), 2: Wait("선행", blockers=(1,))}) == {1}


def test_every_issue_of_a_cycle_is_a_stall_but_not_those_behind_it() -> None:
    assert stalled({1: Wait("a", blockers=(2,)), 2: Wait("b", blockers=(1,)), 3: Wait("c", blockers=(2,))}) == {1, 2}


def test_a_wait_that_can_end_is_a_stall_only_after_the_limit() -> None:
    waits = {1: Wait("진행 중", ends=True), 2: Wait("선행", blockers=(1,))}
    assert stalled(waits, STALL_SEC) == set()
    assert stalled(waits, STALL_SEC + 1) == {1}


def test_a_wait_for_the_owner_is_never_a_stall() -> None:
    assert stalled({1: Wait("막힘", owner=True), 2: Wait("선행", blockers=(1,))}, STALL_SEC * 9) == set()


def test_the_time_without_change_restarts_when_anything_moves(tmp_path: Path) -> None:
    path = tmp_path / "waits.json"
    wait = Wait("진행 중", ends=True, state="a")
    assert track(path, {1: wait}, {1: "x"}, 100.0) == {1: 100.0}
    assert track(path, {1: wait}, {1: "x"}, 200.0) == {1: 100.0}
    assert track(path, {1: wait}, {1: "y"}, 300.0) == {1: 300.0}
    assert track(path, {1: Wait("진행 중", ends=True, state="b")}, {1: "y"}, 400.0) == {1: 400.0}
    assert track(path, {1: Wait("머지 대기", ends=True, state="b")}, {1: "y"}, 500.0) == {1: 500.0}


def test_an_unreadable_record_starts_over(tmp_path: Path) -> None:
    path = tmp_path / "waits.json"
    path.write_text("[1]")
    assert track(path, {1: Wait("a")}, {1: ""}, 5.0) == {1: 5.0}


def _part(number: int, parent: int, state: str = "open") -> dict[str, object]:
    return {"number": number, "author_association": "OWNER", "state": state,
            "body": f"<!-- sca-part: {parent}/1 after= -->\n상위 이슈: #{parent}"}


def test_an_epic_waits_on_the_parts_that_name_it() -> None:
    wait = epic_wait(10, [_part(11, 10), _part(12, 10), _part(13, 99)])  # type: ignore[arg-type]
    assert wait.blockers == (11, 12)


def test_an_epic_without_parts_stops_at_the_front() -> None:
    wait = epic_wait(10, [{"number": 11, "author_association": "OWNER", "body": "상위 이슈 #10."}])
    verdicts = settle({10: wait})
    assert "하위 이슈가 없는" in wait.reason
    assert stalls({10: wait}, verdicts, {10: 0.0}, 0.0) == {10: f"스스로 끝나지 않는다: {wait.reason}"}
