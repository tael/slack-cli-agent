"""left_pending is a log-mode rule: the finding is recorded and the stop is allowed."""

from __future__ import annotations

from slack_cli_agent.guard import finish_review
from slack_cli_agent.guard.finish_review import Turn


class TestLeftPending:
    ANSWER = "교체 작업은 아직 시작하지 않았음."

    def test_records_without_blocking_when_work_is_left_open(self):
        turn = Turn(answer=self.ANSWER, is_owner_turn=True)

        assert finish_review.left_pending(turn) is not None
        assert (d := finish_review.decide(turn)).action == "allow" and [f.name for f in d.logged] == ["left_pending"]

    def test_forced_block_mode_blocks(self):
        turn = Turn(answer=self.ANSWER, is_owner_turn=True)

        assert finish_review.decide(turn, modes={"left_pending": "block"}).action == "block"
