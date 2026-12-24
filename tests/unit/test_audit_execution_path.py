"""The request audit row records the execution path only for interactive-eligible turns."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from pipeline_builders import build_pipeline, make_ctx, ok_response

from slack_cli_agent.core.audit_execution_path import execution_path_fields

_NEW_KEYS = {
    "execution_path", "interactive_teammates", "interactive_permission_denials",
    "interactive_completion_reason", "interactive_incomplete",
}


def _row(*, channel: str, user: str, raw: dict[str, Any] | None = None) -> dict[str, Any]:
    response = replace(ok_response(), raw=raw or {})
    pipeline, deps = build_pipeline(responses=[response])
    pipeline.handle(make_ctx(channel=channel, user=user))
    return deps["audit"].records[-1]


class TestFields:
    def test_empty_without_flag_or_block(self) -> None:
        assert execution_path_fields(False, {}) == {}

    def test_flag_without_block_adds_nothing(self) -> None:
        assert execution_path_fields(True, {}) == {}

    @pytest.mark.parametrize("path", ["interactive", "interactive_fallback"])
    def test_block_path_is_recorded(self, path: str) -> None:
        raw = {"interactive": {"execution_path": path, "teammate_count": 2, "permission_prompts_denied": 1}}
        assert execution_path_fields(True, raw) == {
            "execution_path": path, "interactive_teammates": 2, "interactive_permission_denials": 1,
        }

    def test_block_without_flag_still_recorded(self) -> None:
        raw = {"interactive": {"execution_path": "interactive"}}
        assert execution_path_fields(False, raw) == {"execution_path": "interactive"}

    def test_block_without_path_reads_as_print(self) -> None:
        assert execution_path_fields(False, {"interactive": {}}) == {
            "execution_path": "print",
        }

    def test_non_mapping_block_is_ignored(self) -> None:
        assert execution_path_fields(False, {"interactive": "x"}) == {}

    def test_incomplete_turn_is_recorded(self) -> None:
        block = {"execution_path": "interactive", "completion_reason": "timeout", "incomplete": True}
        assert execution_path_fields(True, {"interactive": block}) == {
            "execution_path": "interactive", "interactive_completion_reason": "timeout",
            "interactive_incomplete": True,
        }

    def test_complete_turn_records_reason_without_incomplete_key(self) -> None:
        block = {"execution_path": "interactive", "completion_reason": "stop"}
        assert execution_path_fields(True, {"interactive": block}) == {
            "execution_path": "interactive", "interactive_completion_reason": "stop",
        }

    def test_block_inside_failed_run_stdout_is_read(self) -> None:
        stdout = (
            '{"type":"result","is_error":true,"interactive":{"execution_path":"interactive",'
            '"completion_reason":"process_exit","incomplete":true}}'
        )
        assert execution_path_fields(True, {"stdout": stdout, "returncode": 1}) == {
            "execution_path": "interactive", "interactive_completion_reason": "process_exit",
            "interactive_incomplete": True,
        }

    @pytest.mark.parametrize("stdout", ["", "garbage", '{"type":"result"}', '{"interactive":3}'])
    def test_stdout_without_block_adds_nothing(self, stdout: str) -> None:
        assert execution_path_fields(True, {"stdout": stdout}) == {}


class TestAuditRow:
    def test_owner_dm_row_records_path(self) -> None:
        block = {"execution_path": "interactive", "teammate_count": 0}
        row = _row(channel="D1", user="UOWNER", raw={"interactive": block})
        assert row["execution_path"] == "interactive"
        assert row["interactive_teammates"] == 0

    def test_owner_dm_without_block_is_unchanged(self) -> None:
        assert "execution_path" not in _row(channel="D1", user="UOWNER")

    @pytest.mark.parametrize(("channel", "user"), [("C1", "UOWNER"), ("D1", "U1"), ("C1", "U1")])
    def test_rows_without_the_flag_are_unchanged(self, channel: str, user: str) -> None:
        row = _row(channel=channel, user=user)
        assert not _NEW_KEYS & row.keys()


def test_cost_row_state_prompt_and_wait_reach_the_audit_fields() -> None:
    raw = {"interactive": {"cost_row": "pending", "cost_wait_sec": 1.02, "prompt_id": "p1"}}
    fields = execution_path_fields(True, raw)
    assert fields["interactive_cost_row"] == "pending"
    assert fields["interactive_cost_wait_sec"] == 1.02
    assert fields["interactive_prompt_id"] == "p1"
