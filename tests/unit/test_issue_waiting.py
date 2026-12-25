"""Following who waits on whom, down to the issues at the front."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

from issue_waiting import Verdict, Wait, settle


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
