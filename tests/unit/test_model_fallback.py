"""A transient outage of one model is retried on fallback models inside the engine.

Only after fallbacks also fail does the runner switch to the alternate engine.

- CodexEngine.detect_model_outage: True only for a one-model outage, not account walls (credit, quota).
- EngineRunner.run: on a model outage, reruns with spec.model_fallbacks in order; no retry
  when tools already ran, time is short, or an account wall was hit.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from test_engine import SETTINGS, codex_profile, pass_policy, profile_with, request

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.runner import EngineRunner


def _ok_jsonl(text: str = "성공") -> str:
    return "\n".join([
        json.dumps({"type": "thread.started", "thread_id": "th-ok"}),
        json.dumps({"type": "item.completed",
                    "item": {"type": "agent_message", "text": text}}),
        json.dumps({"type": "turn.completed",
                    "usage": {"input_tokens": 1, "output_tokens": 1}}),
    ])


class FakeCompleted:
    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _model_in(cmd: list[str]) -> str:
    return cmd[cmd.index("-m") + 1]


def fallback_profile(tmp_path: Path, fallbacks: list[str]) -> Profile:
    primary = {
        "type": "codex", "binary": "codex", "model": "gpt-5.6-sol",
        "model_fallbacks": fallbacks,
    }
    return profile_with(primary, tmp_path=tmp_path)




class TestDetectModelOutage:
    def test_capacity_phrase_is_model_outage(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        assert engine.detect_model_outage("Selected model is at capacity", "") is True

    def test_429_is_model_outage(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        assert engine.detect_model_outage("", "429 Too Many Requests") is True

    def test_account_credit_exhaustion_is_not_a_model_outage(self, tmp_path: Path) -> None:
        # # An account-level wall is the same on any model. No fallback even with a 429 mixed in.
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        text = "429 too many requests\nworkspace is out of credits"
        assert engine.detect_model_outage(text, "") is False

    def test_usage_limit_is_not_a_model_outage_either(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        assert engine.detect_model_outage("you have hit your usage limit", "") is False

    def test_an_unrelated_failure_is_not_a_model_outage(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        assert engine.detect_model_outage("some other error", "") is False

    def test_singles_out_a_turn_in_which_a_tool_ran(self, tmp_path: Path) -> None:
        engine = CodexEngine(codex_profile(tmp_path), SETTINGS)
        assert engine.tools_already_ran('... "command_execution" ...') is True
        assert engine.tools_already_ran("아무 일도 없었다") is False




class TestModelFallbackLoop:
    def _runner(self, fake: Any) -> EngineRunner:
        return EngineRunner(SETTINGS, subprocess_runner=fake, environment_policy=pass_policy())

    def test_primary_model_outage_retries_with_secondary_model(self, tmp_path: Path) -> None:
        profile = fallback_profile(tmp_path, ["gpt-5.6-terra"])
        engine = CodexEngine(profile, SETTINGS)
        tried: list[str] = []

        def fake(cmd, cwd, timeout, **kwargs):
            model = _model_in(cmd)
            tried.append(model)
            if model == "gpt-5.6-sol":
                return FakeCompleted("Selected model is at capacity", "", 1)
            return FakeCompleted(_ok_jsonl("폴백 답변"), "", 0)

        resp = self._runner(fake).run(engine, request(model=None))

        assert tried == ["gpt-5.6-sol", "gpt-5.6-terra"]
        assert resp.ok is True
        assert resp.body == "폴백 답변"
        assert resp.model_asked == "gpt-5.6-terra"

    def test_a_turn_in_which_a_tool_ran_does_not_fall_back(self, tmp_path: Path) -> None:
        # # Rerunning would perform the same write twice. Return the first model's failure as is.
        profile = fallback_profile(tmp_path, ["gpt-5.6-terra"])
        engine = CodexEngine(profile, SETTINGS)
        tried: list[str] = []

        def fake(cmd, cwd, timeout, **kwargs):
            tried.append(_model_in(cmd))
            out = 'Selected model is at capacity\n{"type":"item.started","item":{"type":"command_execution"}}'
            return FakeCompleted(out, "", 1)

        resp = self._runner(fake).run(engine, request(model=None))

        assert tried == ["gpt-5.6-sol"]
        assert resp.ok is False

    def test_account_wall_does_not_fall_back(self, tmp_path: Path) -> None:
        profile = fallback_profile(tmp_path, ["gpt-5.6-terra"])
        engine = CodexEngine(profile, SETTINGS)
        tried: list[str] = []

        def fake(cmd, cwd, timeout, **kwargs):
            tried.append(_model_in(cmd))
            return FakeCompleted("workspace is out of credits", "", 1)

        resp = self._runner(fake).run(engine, request(model=None))

        assert tried == ["gpt-5.6-sol"]
        assert resp.ok is False

    def test_a_failure_that_is_not_a_model_outage_does_not_fall_back(self, tmp_path: Path) -> None:
        profile = fallback_profile(tmp_path, ["gpt-5.6-terra"])
        engine = CodexEngine(profile, SETTINGS)
        tried: list[str] = []

        def fake(cmd, cwd, timeout, **kwargs):
            tried.append(_model_in(cmd))
            return FakeCompleted("", "그냥 실패", 1)

        resp = self._runner(fake).run(engine, request(model=None))

        assert tried == ["gpt-5.6-sol"]
        assert resp.ok is False

    def test_runs_once_when_fallback_is_not_configured(self, tmp_path: Path) -> None:
        # # Default (no fallback list): run once with no retry, as before.
        profile = codex_profile(tmp_path)
        engine = CodexEngine(profile, SETTINGS)
        tried: list[str] = []

        def fake(cmd, cwd, timeout, **kwargs):
            tried.append(_model_in(cmd))
            return FakeCompleted("Selected model is at capacity", "", 1)

        resp = self._runner(fake).run(engine, request(model="gpt-5.6-sol"))

        assert tried == ["gpt-5.6-sol"]
        assert resp.ok is False

    def test_when_every_model_is_down_it_returns_the_last_failure(self, tmp_path: Path) -> None:
        profile = fallback_profile(tmp_path, ["gpt-5.6-terra"])
        engine = CodexEngine(profile, SETTINGS)
        tried: list[str] = []

        def fake(cmd, cwd, timeout, **kwargs):
            tried.append(_model_in(cmd))
            return FakeCompleted("Selected model is at capacity", "", 1)

        resp = self._runner(fake).run(engine, request(model=None))

        assert tried == ["gpt-5.6-sol", "gpt-5.6-terra"]
        assert resp.ok is False
        assert resp.model_asked == "gpt-5.6-terra"


def test_codex_model_unsupported_is_detected_apart_from_usage_limit() -> None:
    from slack_cli_agent.engine.base import EngineResponse
    from slack_cli_agent.engine.codex import CodexEngine

    message = "The 'gpt-5.6-sol' model is not supported when using Codex with a ChatGPT account."
    stdout = json.dumps({"type": "error", "message": message}) + "\n"
    response = EngineResponse.failure("x", "nonzero_exit", raw={"stdout": stdout, "stderr": ""})
    engine = CodexEngine.__new__(CodexEngine)
    assert "not supported" in (engine.detect_model_unsupported(response) or "")
    assert engine.detect_usage_limit(response) is None


def test_recovery_note_for_model_unsupported_names_the_profile_fix(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from slack_cli_agent.admin.engine_commands import _recovery_note
    from slack_cli_agent.engine.switcher import EngineSwitcher

    switcher = EngineSwitcher(tmp_path / "switch.json")
    switcher.begin_switch("d", engine_name="claude", reason=EngineSwitcher.MODEL_UNSUPPORTED,
                          probe_ok=True, probe_detail="", auto_approve=True)
    assert "모델" in _recovery_note(switcher, "codex")
