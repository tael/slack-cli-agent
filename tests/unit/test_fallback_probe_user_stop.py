"""A user stop during the secondary check must not leave the shared switch state behind."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from engine_support import named
from test_engine import SETTINGS, FakeCompleted, RecordingEngine, codex_profile, pass_policy, request

from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine
from slack_cli_agent.engine.switcher import EngineSwitcher
from slack_cli_agent.engine.turn_cancel import TurnCancel, holding_cancel
from slack_cli_agent.session.manager import AUTH_FAILURE_REASON, USAGE_LIMIT_REASON


def _response(ok: bool, body: str, failure_reason: str | None = None) -> EngineResponse:
    return EngineResponse(
        ok=ok, body=body, session_id=None, model_actual=None, elapsed=0.0, turns=None, usage=None,
        failure_reason=failure_reason,
    )


class _Primary(RecordingEngine):
    def detect_auth_failure(self, response: EngineResponse) -> str | None:
        return response.body if response.failure_reason == AUTH_FAILURE_REASON else None


class _Secondary(RecordingEngine):
    """Runs `during` while its first run, the check, is in progress."""

    during: Callable[[], None] | None = None

    def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
        during, self.during = self.during, None
        if during is not None:
            during()
        return super().parse(stdout, stderr, returncode)


def _build(tmp_path: Path, reason: str) -> tuple[FallbackEngine, Any, EngineSwitcher, list[str]]:
    profile = codex_profile(tmp_path)
    primary = named(_Primary, "codex")(profile, SETTINGS, response=_response(False, "막힘", reason))
    secondary = named(_Secondary, "claude")(profile, SETTINGS, response=_response(True, "secondary"))
    switcher = EngineSwitcher(tmp_path / "engine_state.json")
    runner = EngineRunner(
        SETTINGS, subprocess_runner=lambda *_args, **_kwargs: FakeCompleted(stdout="", returncode=0),
        environment_policy=pass_policy(),
    )
    sent: list[str] = []
    return FallbackEngine(primary, secondary, switcher, runner, notify=sent.append), secondary, switcher, sent


@pytest.mark.parametrize("reason", [USAGE_LIMIT_REASON, AUTH_FAILURE_REASON])
@pytest.mark.parametrize("probe_ok", [False, True])
def test_a_stop_during_the_check_leaves_no_switch_and_the_next_turn_checks_again(
    tmp_path: Path, reason: str, probe_ok: bool,
) -> None:
    engine, secondary, switcher, sent = _build(tmp_path, reason)
    answer = secondary._response
    secondary._response = answer if probe_ok else _response(False, "", "nonzero_exit")
    cancel = TurnCancel()
    secondary.during = cancel.cancel

    with holding_cancel(cancel):
        stopped = engine.run(request())

    assert not stopped.ok
    assert stopped.failure_reason == reason
    assert switcher.load() == {}
    assert sent == []
    assert len(secondary.built) == 1

    secondary._response = answer
    with holding_cancel(TurnCancel()):
        following = engine.run(request())

    assert following.body == "secondary"
    assert switcher.load()["approval"] == "approved"
    assert len(sent) == 1
    assert len(secondary.built) == 3
