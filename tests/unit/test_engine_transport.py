"""EngineRunner's optional execution transport: None keeps the subprocess path, a transport replaces only the call."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from engine_support import named
from test_engine import (
    SETTINGS,
    FakeCompleted,
    RecordingEngine,
    claude_profile,
    codex_profile,
    pass_policy,
    request,
)

from slack_cli_agent.engine.base import EngineRequest, EngineResponse
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.runner import EngineRunner, FallbackEngine
from slack_cli_agent.engine.switcher import EngineSwitcher
from slack_cli_agent.engine.transport import Transport


class FakeTransport:
    def __init__(self, stdout: str = "", stderr: str = "", returncode: int = 0,
                 raises: BaseException | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._completed = FakeCompleted(stdout=stdout, stderr=stderr, returncode=returncode)
        self._raises = raises

    def run(
        self, cmd: list[str], cwd: str, timeout: float, env: Mapping[str, str] | None = None,
        on_stdout_line: Callable[[str], None] | None = None,
    ) -> FakeCompleted:
        self.calls.append({"cmd": cmd, "cwd": cwd, "timeout": timeout, "env": env})
        if self._raises is not None:
            raise self._raises
        return self._completed


class TransportEngine(RecordingEngine):
    name = "claude"

    def __init__(self, *args: Any, transport: Transport | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.transport = transport

    def transport_for(self, request: EngineRequest) -> Transport | None:
        return self.transport

    def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
        response = super().parse(stdout, stderr, returncode)
        if "LIMIT" in stdout:
            return EngineResponse(
                ok=False, body="한도 소진", session_id=None, model_actual=None, elapsed=0, turns=None,
                usage=None, failure_reason="usage_limit", user_facing=True,
            )
        return response


def _subprocess_double(calls: list[Any]) -> Callable[..., FakeCompleted]:
    def fake_subprocess(cmd: list[str], cwd: str, timeout: float, env: Any = None) -> FakeCompleted:
        calls.append(cmd)
        return FakeCompleted(stdout="서브프로세스", returncode=0)

    return fake_subprocess


class TestDefaultPath:
    def test_engines_default_to_no_transport(self, tmp_path: Path) -> None:
        assert ClaudeEngine(claude_profile(tmp_path), SETTINGS).transport_for(request()) is None
        assert RecordingEngine(claude_profile(tmp_path), SETTINGS).transport_for(request()) is None

    def test_none_transport_uses_the_subprocess_runner(self, tmp_path: Path) -> None:
        calls: list[Any] = []
        engine = TransportEngine(claude_profile(tmp_path), SETTINGS, transport=None)
        runner = EngineRunner(SETTINGS, subprocess_runner=_subprocess_double(calls), environment_policy=pass_policy())
        response = runner.run(engine, request())
        assert response.body == "서브프로세스"
        assert calls == [["fake-bin", "안녕"]]


class TestTransportPath:
    def test_transport_replaces_the_subprocess_call_and_gets_its_arguments(self, tmp_path: Path) -> None:
        calls: list[Any] = []
        transport = FakeTransport(stdout="전송 답변")
        engine = TransportEngine(claude_profile(tmp_path), SETTINGS, transport=transport)
        runner = EngineRunner(SETTINGS, subprocess_runner=_subprocess_double(calls), environment_policy=pass_policy())
        req = request()
        response = runner.run(engine, req, timeout_sec=123.0)
        assert calls == []
        assert response.body == "전송 답변"
        assert response.engine == "claude"
        call = transport.calls[0]
        assert call["cmd"] == ["fake-bin", "안녕"]
        assert call["cwd"] == str(req.workdir)
        assert call["timeout"] == 123.0
        assert "TURN_DEADLINE" in call["env"]

    def test_parse_receives_transport_output(self, tmp_path: Path) -> None:
        engine = TransportEngine(
            claude_profile(tmp_path), SETTINGS, transport=FakeTransport("out", "err", 3),
        )
        runner = EngineRunner(SETTINGS, subprocess_runner=_subprocess_double([]), environment_policy=pass_policy())
        response = runner.run(engine, request())
        assert engine.parsed == [("out", "err", 3)]
        assert response.ok is False

    def test_timeout_from_transport_becomes_timeout_response(self, tmp_path: Path) -> None:
        transport = FakeTransport(raises=subprocess.TimeoutExpired(cmd="x", timeout=5, output="", stderr=""))
        engine = TransportEngine(claude_profile(tmp_path), SETTINGS, transport=transport)
        runner = EngineRunner(SETTINGS, subprocess_runner=_subprocess_double([]), environment_policy=pass_policy())
        response = runner.run(engine, request())
        assert response.ok is False
        assert response.failure_reason == "timeout"

    def test_usage_limit_in_transport_output_still_switches_to_the_fallback(self, tmp_path: Path) -> None:
        profile = codex_profile(tmp_path)
        primary = named(TransportEngine, "claude")(profile, SETTINGS, transport=FakeTransport("LIMIT"))
        secondary = named(RecordingEngine, "codex")(
            profile, SETTINGS,
            response=EngineResponse(ok=True, body="OK", session_id=None, model_actual=None,
                                    elapsed=0, turns=None, usage=None),
        )
        switcher = EngineSwitcher(tmp_path / "engine_state.json")
        runner = EngineRunner(SETTINGS, subprocess_runner=_subprocess_double([]), environment_policy=pass_policy())
        fallback = FallbackEngine(primary, secondary, switcher, runner)
        response = fallback.run(request())
        assert response.body == "OK"
        assert switcher.is_switched() is True
