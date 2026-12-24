"""Paths the package derives for itself follow the running bot's state directory."""

from __future__ import annotations

from pathlib import Path

import pytest
from application_support import transcript_builder
from test_application import FakeSlackClient, write_profile

from slack_cli_agent.config.settings import RuntimeSettings, retrieval_config_from
from slack_cli_agent.core.access import SelfMembership
from slack_cli_agent.core.application import Application
from slack_cli_agent.guard.codex_finish_review import turn_from_codex_items
from slack_cli_agent.guard.finish_checks import ToolCall, Turn, ask_before_search
from slack_cli_agent.guard.finish_review import RULE_SPECS, render_guidance
from slack_cli_agent.prompt.retrieval import RetrievalConfig, retrieve
from slack_cli_agent.reliability.channel_join import mark_self_join

#: A state directory laid out like one an existing installation already uses.
STATE = "/Users/x/.examplebot"
ASK = "로그인 비밀번호를 알려 주세요."
KEYCHAIN = ToolCall(name="Bash", input={"command": "security find-generic-password -s a"}, result="x")


def _grep(path: str) -> ToolCall:
    return ToolCall(name="Grep", input={"pattern": "pw", "path": path}, result="x")


def _asked(path: str, state_dir: str = STATE) -> str | None:
    return ask_before_search(Turn(answer=ASK, tool_calls=(KEYCHAIN, _grep(path)), state_dir=state_dir))


def test_default_config_names_no_path() -> None:
    assert RetrievalConfig().roots == ()
    assert not [glob for glob in RetrievalConfig().deny_globs if Path(glob).is_absolute()]


def test_memory_and_private_roots_follow_the_state_directory(tmp_path: Path) -> None:
    config = retrieval_config_from({}, tmp_path)
    assert [(root.path, root.kind) for root in config.roots] == [(str(tmp_path / "memory"), "memory")]
    assert str(tmp_path / "private") + "/**" in config.deny_globs


def test_settings_take_the_state_directory(tmp_path: Path) -> None:
    config = RuntimeSettings(retrieval={"enabled": True}).retrieval_config(tmp_path)
    assert config.roots[0].path == str(tmp_path / "memory")


def test_a_bot_reads_its_own_memory_and_not_its_private_directory(tmp_path: Path) -> None:
    note = "---\nmetadata:\n  type: reference\n---\n# 노트\n\n고유단어\n"
    for relative in ("own/memory/a.md", "own/private/b.md", "other/memory/c.md"):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text(note, encoding="utf-8")
    (tmp_path / "own/memory/link.md").symlink_to(tmp_path / "own/private/b.md")

    found = retrieve("고유단어", retrieval_config_from({"enabled": True, "min_score": 0}, tmp_path / "own"))

    assert [excerpt.path for excerpt in found] == [str(tmp_path / "own/memory/a.md")]


@pytest.mark.parametrize(
    "path",
    [f"{STATE}/memory", "~/.examplebot/memory", "$HOME/.examplebot/memory/a.md", "$SCA_STATE_DIR/memory",
     "${SCA_STATE_DIR}/memory"],
)
def test_a_search_of_the_state_memory_counts_as_a_source(path: str) -> None:
    assert _asked(path) is None


@pytest.mark.parametrize("path", ["/Users/x/.other/memory", "/Users/x/my.examplebot/memory", "/Users/x/memory"])
def test_a_search_of_another_memory_does_not_count(path: str) -> None:
    assert _asked(path) == "탐색 원천 1종(keychain), 필요 2종"


def test_without_a_state_directory_only_the_variable_form_counts() -> None:
    assert _asked("/Users/x/.examplebot/memory", state_dir="") == "탐색 원천 1종(keychain), 필요 2종"
    assert _asked("$SCA_STATE_DIR/memory", state_dir="") is None


def test_the_guidance_points_at_the_running_bot_memory() -> None:
    assert "($SCA_STATE_DIR/memory)" in render_guidance(RULE_SPECS["ask_before_search"], "x")


def test_codex_turn_takes_the_state_directory_from_env() -> None:
    turn = turn_from_codex_items([], answer="a", user_prompt="", env={"SCA_STATE_DIR": STATE})
    assert turn.state_dir == STATE


def test_a_self_join_mark_is_consumed_only_from_the_same_state_directory(tmp_path: Path) -> None:
    mark_self_join(tmp_path / "own", "C1")
    assert SelfMembership(state_dir=tmp_path / "other").joined_by_itself("C1") is False
    assert SelfMembership().joined_by_itself("C1") is False
    assert SelfMembership(state_dir=tmp_path / "own").joined_by_itself("C1") is True


def test_the_application_hands_its_state_directory_to_every_consumer(tmp_path: Path) -> None:
    app = Application(write_profile(tmp_path), FakeSlackClient())
    state = tmp_path / "state"
    try:
        assert app._retrieval_config().roots[0].path == str(state / "memory")
        assert app._codex_review_source().state_dir == state
        assert transcript_builder(app)._state_dir == state
    finally:
        app.close()
