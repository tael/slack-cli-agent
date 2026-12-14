"""core/owner_turn: a run with every turn marker erased is judged by process ancestry."""

from __future__ import annotations

import pytest

from slack_cli_agent.core import owner_turn

_OWNER = {"TURN_ID": "C1:1.2", "SCA_OWNER_TURN": "C1:1.2"}


def _chain(*commands: str):
    """parent_of for pids 100, 101, ... where each one's parent is the next."""
    def parent_of(pid: int) -> tuple[int, str] | None:
        index = pid - 100
        if index >= len(commands):
            return None
        return pid + 1 if index + 1 < len(commands) else 1, commands[index]
    return parent_of


def test_engine_ancestor_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(owner_turn.os, "getppid", lambda: 100)
    chain = _chain("bash /tmp/x.sh", "zsh -c run", "claude --print", "launchd")
    assert owner_turn.engine_ancestor(chain)
    assert owner_turn.engine_ancestor(_chain("sh", "node /opt/bin/claude --x", "login"))


def test_no_engine_ancestor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(owner_turn.os, "getppid", lambda: 100)
    assert not owner_turn.engine_ancestor(_chain("zsh", "Terminal", "launchd"))
    assert not owner_turn.engine_ancestor(_chain("zsh", "vim claude-notes.md"))
    assert not owner_turn.engine_ancestor(lambda pid: None)


def test_refusal_without_markers_depends_on_ancestry() -> None:
    assert owner_turn.owner_turn_refusal({}, lambda: True) == owner_turn.NOT_OWNER_TURN
    assert owner_turn.owner_turn_refusal({}, lambda: False) is None


def test_refusal_with_markers_ignores_ancestry() -> None:
    assert owner_turn.owner_turn_refusal({"TURN_ID": "t"}, lambda: False) == owner_turn.NOT_OWNER_TURN
    assert owner_turn.owner_turn_refusal({"BOT_PROFILE": "p"}, lambda: False) == owner_turn.NOT_OWNER_TURN
    assert owner_turn.owner_turn_refusal(_OWNER, lambda: True) is None


def test_ps_parent_reads_this_process() -> None:
    import os

    found = owner_turn._ps_parent(os.getpid())
    assert found is not None
    assert found[0] == os.getppid()
