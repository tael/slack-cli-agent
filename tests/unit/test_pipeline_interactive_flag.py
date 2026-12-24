"""interactive_session is set only on the owner DM main turn; every extra engine call forces it off."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
from pipeline_builders import (
    FakeLateAddendum,
    _RequestsRerunOnce,
    build_pipeline,
    make_ctx,
    ok_response,
)

import slack_cli_agent.core.pipeline_finish_review as finish_review_module
import slack_cli_agent.core.pipeline_reply as reply_module


def _flags(parts: dict[str, Any]) -> list[bool]:
    return [call.interactive_session for call in parts["runner"].calls]


class TestMainTurnFlag:
    def test_owner_dm_turn_is_interactive(self) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response()])
        pipeline.handle(make_ctx(channel="D1", user="UOWNER"))
        assert _flags(parts) == [True]

    @pytest.mark.parametrize(("channel", "user"), [("C1", "UOWNER"), ("D1", "U1"), ("C1", "U1")])
    def test_other_turns_stay_off(self, channel: str, user: str) -> None:
        pipeline, parts = build_pipeline(responses=[ok_response()])
        pipeline.handle(make_ctx(channel=channel, user=user))
        assert _flags(parts) == [False]


class TestExtraCallsStayOff:
    def test_guard_rewrite_call_is_off(self, tmp_path: Path) -> None:
        pipeline, parts = build_pipeline(
            responses=[ok_response("원본"), ok_response("다시 쓴 답")],
            guards=[_RequestsRerunOnce()],
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(channel="D1", user="UOWNER"))
        assert _flags(parts) == [True, False]

    def test_late_addendum_call_is_off(self, tmp_path: Path) -> None:
        pipeline, parts = build_pipeline(
            responses=[ok_response("첫 답"), ok_response("반영한 답")],
            late_addendum=FakeLateAddendum("새 말", "1700000009.000000"),
            tmp_path=tmp_path,
        )
        pipeline.handle(make_ctx(channel="D1", user="UOWNER"))
        assert _flags(parts) == [True, False]

    @pytest.mark.parametrize("module", [reply_module, finish_review_module])
    def test_every_replaced_request_handed_to_the_invoker_sets_the_flag_off(self, module: Any) -> None:
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        replaced = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "replace"
            and any(keyword.arg in ("resume", "session_id") for keyword in node.keywords)
        ]
        assert replaced
        for node in replaced:
            flag = next((k for k in node.keywords if k.arg == "interactive_session"), None)
            assert flag is not None, f"line {node.lineno}"
            assert isinstance(flag.value, ast.Constant) and flag.value.value is False
