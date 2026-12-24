"""Primary-engine recovery probe, and the model named in the footer.

- the recovery probe resumed claude with the secondary's session id, failed, and read that
  failure as "not recovered", so it stayed on the fallback forever
- the footer printed the channel's configured model, so fallback turns claimed the primary's
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from engine_support import named
from test_engine import SETTINGS, FakeCompleted, RecordingEngine, codex_profile, pass_policy

from slack_cli_agent.core.pipeline_deps import TurnInspection
from slack_cli_agent.core.pipeline_footer import TurnInspector
from slack_cli_agent.engine.base import Engine, EngineRequest, EngineResponse
from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine
from slack_cli_agent.engine.switcher import EngineSwitcher


def _fallback(tmp_path: Path, returncodes: list[int]):
    profile = codex_profile(tmp_path)
    primary = named(RecordingEngine, "claude")(profile, SETTINGS)
    secondary = named(RecordingEngine, "codex")(profile, SETTINGS)
    switcher = EngineSwitcher(tmp_path / "engine_state.json")
    codes = iter(returncodes)
    runner = EngineRunner(
        SETTINGS,
        subprocess_runner=lambda cmd, cwd, timeout, env=None: FakeCompleted(
            stdout="답", returncode=next(codes)),
        environment_policy=pass_policy(),
    )
    fallback = FallbackEngine(primary, secondary, switcher, runner)
    fallback._notify_recovery = lambda: None  # type: ignore[method-assign]
    return fallback, primary, switcher


def _request(resume: bool) -> EngineRequest:
    return EngineRequest(
        prompt="p", system_prompt="", session_id="codex-thread" if resume else None,
        resume=resume, model=None, effort="", workdir=Path("/tmp"),
    )


class TestReturnCheckNotTiedToSecondSession:
    def test_when_continuing_fails_rechecks_with_new_session(self, tmp_path) -> None:
        fallback, primary, switcher = _fallback(tmp_path, [1, 0])
        switcher.begin_switch("auth", engine_name="codex", auto_approve=True)

        response = fallback._probe_primary_recovery(_request(resume=True))

        assert response is not None and response.ok
        assert [r.resume for r in primary.built] == [True, False]
        assert primary.built[1].session_id != "codex-thread"
        assert not switcher.is_switched()

    def test_keeps_switch_if_new_session_also_fails(self, tmp_path) -> None:
        fallback, primary, switcher = _fallback(tmp_path, [1, 1])
        switcher.begin_switch("auth", engine_name="codex", auto_approve=True)

        assert fallback._probe_primary_recovery(_request(resume=True)) is None
        assert len(primary.built) == 2
        assert switcher.is_switched()

    def test_new_session_request_is_confirmed_only_once(self, tmp_path) -> None:
        fallback, primary, switcher = _fallback(tmp_path, [1])
        switcher.begin_switch("auth", engine_name="codex", auto_approve=True)

        assert fallback._probe_primary_recovery(_request(resume=False)) is None
        assert len(primary.built) == 1


def _response(**kw: Any) -> EngineResponse:
    base = EngineResponse(ok=True, body="b", session_id=None, model_actual=None,
                          elapsed=0.0, turns=None, usage=None)
    return replace(base, **kw)


def _inspector(engine: object) -> TurnInspector:
    return TurnInspector(cast(Engine, engine), TurnInspection())


class TestFooterModelIsActuallyRunModel:
    _engine = SimpleNamespace(secondary=SimpleNamespace(name="codex"))

    def test_uses_model_cli_reported(self) -> None:
        shown = _inspector(self._engine).footer_model(
            "claude-opus-5-5",
            _response(model_actual="claude-sonnet-5-5", engine="claude"))
        assert shown == "claude-sonnet-5-5"

    def test_an_alternate_executor_turn_does_not_use_the_config_value(self) -> None:
        shown = _inspector(self._engine).footer_model(
            "claude-opus-5-5",
            _response(engine="codex", model_asked="gpt-5.6-sol"))
        assert shown == "gpt-5.6-sol (codex 대체 실행기)"
        assert "claude" not in shown

    def test_it_uses_the_config_value_only_when_unknown(self) -> None:
        shown = _inspector(self._engine).footer_model(
            "claude-opus-5-5", _response(engine="claude"))
        assert shown == "claude-opus-5-5"
