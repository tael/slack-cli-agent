"""Finish verify keeps this request's tool results across the bot's own rewrite prompts."""

from __future__ import annotations

from slack_cli_agent.guard import finish_review
from slack_cli_agent.guard.watch import watch_needs_action_prompt
from slack_cli_agent.slack.late_addendum import late_addendum_prompt


def _tool_round(tool_id: str, command: str, output: str) -> list[dict]:
    return [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": command}},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": tool_id, "content": output},
        ]}},
    ]


class TestRewritePromptKeepsEvidence:
    def _rows_with(self, follow_up: str) -> list[dict]:
        return [
            {"type": "user", "message": {"content": "[bot value]\n\nlisten check please"}},
            *_tool_round("t1", "lsof -i", "gwscli LISTEN 127.0.0.1:55547"),
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "listener is up"}]}},
            {"type": "queue-operation", "operation": "enqueue", "content": follow_up},
            {"type": "queue-operation", "operation": "dequeue"},
            {"type": "user", "message": {"content": follow_up}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "listener is up"}]}},
        ]

    def test_late_addendum_prompt_does_not_cut_earlier_tool_results(self):
        rows = self._rows_with(late_addendum_prompt("[10:00:00 someone]\nand also this"))

        turn = finish_review.turn_from_transcript_rows(rows)

        assert [c.result for c in turn.tool_calls] == ["gwscli LISTEN 127.0.0.1:55547"]
        assert turn.user_prompt == "[bot value]\n\nlisten check please"

    def test_watch_rewrite_prompt_does_not_cut_earlier_tool_results(self):
        rows = self._rows_with(watch_needs_action_prompt("answer body", "13:55 check"))

        turn = finish_review.turn_from_transcript_rows(rows)

        assert [c.result for c in turn.tool_calls] == ["gwscli LISTEN 127.0.0.1:55547"]

    def test_real_new_request_still_starts_a_new_turn(self):
        rows = self._rows_with("a genuinely new question")

        turn = finish_review.turn_from_transcript_rows(rows)

        assert turn.tool_calls == ()
        assert turn.user_prompt == "a genuinely new question"

    def test_rewrite_prompt_after_new_request_keeps_only_that_request(self):
        rows = [
            {"type": "user", "message": {"content": "old request"}},
            *_tool_round("t0", "date", "old output"),
            {"type": "user", "message": {"content": "new request"}},
            *_tool_round("t1", "uptime", "new output"),
            {"type": "user", "message": {"content": late_addendum_prompt("[x]\nmore")}},
        ]

        turn = finish_review.turn_from_transcript_rows(rows)

        assert [c.result for c in turn.tool_calls] == ["new output"]
        assert turn.user_prompt == "new request"
