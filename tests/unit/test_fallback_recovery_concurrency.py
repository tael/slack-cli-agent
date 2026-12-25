"""Turns that overlap a recovery check of the primary engine."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from engine_support import named
from test_engine import SETTINGS, FakeCompleted, RecordingEngine, codex_profile, pass_policy, request

from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine
from slack_cli_agent.engine.switcher import EngineSwitcher

WAIT_SEC = 10.0


def _response(ok: bool, body: str) -> EngineResponse:
    return EngineResponse(
        ok=ok, body=body, session_id=None, model_actual=None, elapsed=0.0, turns=None, usage=None,
    )


class _GatedPrimary(RecordingEngine):
    """Holds the first run at its answer until the test lets it go."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.entered = threading.Event()
        self.leave = threading.Event()

    def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
        first = not self.entered.is_set()
        self.entered.set()
        if first:
            assert self.leave.wait(WAIT_SEC)
        return super().parse(stdout, stderr, returncode)


def _engine(tmp_path: Path, primary: RecordingEngine, sent: list[str],
            switcher: EngineSwitcher) -> FallbackEngine:
    secondary = named(RecordingEngine, "claude")(
        codex_profile(tmp_path), SETTINGS, response=_response(True, "secondary"))
    runner = EngineRunner(
        SETTINGS, subprocess_runner=lambda *_args, **_kwargs: FakeCompleted(stdout="", returncode=0),
        environment_policy=pass_policy(),
    )
    return FallbackEngine(primary, secondary, switcher, runner, notify=sent.append)


def _switched(path: Path) -> EngineSwitcher:
    switcher = EngineSwitcher(path)
    switcher.begin_switch("weekly limit", engine_name="claude", probe_ok=True, auto_approve=True)
    switcher.mark_probed(0.0)
    return switcher


@pytest.mark.parametrize("recovers", [True, False])
def test_only_one_of_two_overlapping_turns_checks_the_primary(tmp_path: Path, recovers: bool) -> None:
    path = tmp_path / "engine_state.json"
    switcher = _switched(path)
    primary = named(_GatedPrimary, "codex")(
        codex_profile(tmp_path), SETTINGS, response=_response(recovers, "primary"))
    sent: list[str] = []
    checking = _engine(tmp_path, primary, sent, switcher)
    other = _engine(tmp_path, primary, sent, EngineSwitcher(path))

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(checking.run, request())
        try:
            assert primary.entered.wait(WAIT_SEC)
            overlapping = other.run(request())
        finally:
            primary.leave.set()
        checked = first.result(WAIT_SEC)

    assert overlapping.body == "secondary"
    assert checked.body == ("primary" if recovers else "secondary")
    assert len(primary.built) == 1
    assert len(sent) == (1 if recovers else 0)
    assert switcher.is_switched() is not recovers


def test_a_turn_that_saw_the_switch_just_before_recovery_runs_on_the_primary(tmp_path: Path) -> None:
    path = tmp_path / "engine_state.json"
    _switched(path)

    class RecoveredAfterFirstRead(EngineSwitcher):
        def load(self) -> dict[str, Any]:
            state = super().load()
            path.unlink(missing_ok=True)
            return state

    primary = named(RecordingEngine, "codex")(
        codex_profile(tmp_path), SETTINGS, response=_response(True, "primary"))
    sent: list[str] = []

    response = _engine(tmp_path, primary, sent, RecoveredAfterFirstRead(path)).run(request())

    assert response.body == "primary"
    assert sent == []


def test_a_reader_that_opened_the_state_before_a_save_still_reads_the_old_state(tmp_path: Path) -> None:
    path = tmp_path / "engine_state.json"
    switcher = _switched(path)
    before = path.read_text(encoding="utf-8")

    with path.open(encoding="utf-8") as reader:
        switcher.deny()
        assert reader.read() == before

    assert switcher.load()["approval"] == "denied"


def test_an_approval_that_arrives_after_recovery_does_not_bring_the_switch_back(tmp_path: Path) -> None:
    switcher = _switched(tmp_path / "engine_state.json")
    switcher.recover()

    switcher.approve()

    assert switcher.load() == {}
