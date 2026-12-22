from __future__ import annotations

import pytest
from test_pipeline import build_pipeline, make_ctx, ok_response

from slack_cli_agent.auth.tools import ToolPolicy
from slack_cli_agent.core.meta_turn import META_TURN_NOTE, is_meta_turn
from slack_cli_agent.engine.tool_selection import ToolAccess

THREAD = {"ts": "1700000002.000200", "thread_ts": "1700000001.000100"}


@pytest.mark.parametrize("text", [
    "그렇게 찾나", "<@UBOT> 그렇게 찾나?", "왜 그렇게 오래 걸려",
    "이게 최선이야?", "토큰 너무 많이 썼네", "뭐 하는 거야",
])
def test_feedback_text_is_a_meta_turn(text: str) -> None:
    assert is_meta_turn(text)


@pytest.mark.parametrize("text", [
    "", "안녕", "잘못된 설정 고쳐줘", "그렇게 찾아서 알려줘", "https://example.com 왜 이렇게 느려",
    "그렇게 찾나" + " 자세한 배경은 이렇다" * 5,
])
def test_task_or_plain_text_is_not(text: str) -> None:
    assert not is_meta_turn(text)


def _pipeline():
    policy = ToolPolicy(base_tools=("Read", "Grep"), owner_tools=("Write",))
    return build_pipeline(responses=[ok_response()], tool_policy=policy)


def test_meta_turn_in_a_thread_runs_with_no_tools() -> None:
    pipeline, parts = _pipeline()

    pipeline.handle(make_ctx(user="UOWNER", text="그렇게 찾나", **THREAD))

    request = parts["runner"].calls[0]
    assert request.tools.access is ToolAccess.FORBIDDEN
    assert META_TURN_NOTE in request.prompt
    assert len(parts["runner"].calls) == 1


def test_top_level_message_keeps_its_tools() -> None:
    pipeline, parts = _pipeline()

    pipeline.handle(make_ctx(user="UOWNER", text="그렇게 찾나"))

    request = parts["runner"].calls[0]
    assert request.tools.names == ("Read", "Grep", "Write")
    assert META_TURN_NOTE not in request.prompt


def test_task_in_a_thread_keeps_its_tools() -> None:
    pipeline, parts = _pipeline()

    pipeline.handle(make_ctx(user="UOWNER", text="로그 확인해 줘", **THREAD))

    assert parts["runner"].calls[0].tools.names == ("Read", "Grep", "Write")
