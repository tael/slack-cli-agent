"""What a timed-out or failed engine run still reports.

The session ID and the tokens spent are the CLI's, not ours; dropping them on
a failure loses the spend in the audit row and points the slow-request report
at a provisional ID that names no transcript.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import EngineRequest, EngineResponse, Usage
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.environment import EngineEnvironmentPolicy
from slack_cli_agent.engine.runner import OUTPUT_TRUNCATED_RAW_KEY, EngineRunner
from slack_cli_agent.engine.stream import StreamedProcess

SETTINGS = RuntimeSettings()


class 통과정책(EngineEnvironmentPolicy):
    def __init__(self) -> None:
        super().__init__("test")

    def _base_env(self, source_env: Mapping[str, str]) -> dict[str, str]:
        return dict(source_env)


def _profile(tmp_path: Path, primary: dict[str, Any]) -> Profile:
    return Profile.from_dict({
        "name": "t",
        "primary_engine": primary,
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "state_dir": str(tmp_path / "state"),
    })


def _request(**overrides: Any) -> EngineRequest:
    base: dict[str, Any] = {
        "prompt": "안녕", "system_prompt": "s",
        "session_id": "11111111-1111-1111-1111-111111111111", "resume": False,
        "model": "m", "effort": "medium", "workdir": Path("/tmp/work"),
    }
    base.update(overrides)
    return EngineRequest(**base)


class 명령고정코덱스(CodexEngine):
    def prepare(self, request: EngineRequest) -> None:
        return None

    def build_command(self, request: EngineRequest) -> list[str]:
        return ["codex"]


class 명령고정클로드(ClaudeEngine):
    def prepare(self, request: EngineRequest) -> None:
        return None

    def build_command(self, request: EngineRequest) -> list[str]:
        return ["claude"]


def _timeout_runner(stdout: str, stderr: str = "") -> EngineRunner:
    def fake_subprocess(cmd, cwd, timeout, env=None, on_stdout_line=None):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout, output=stdout, stderr=stderr)

    return EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())


def _claude_result(**overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "result", "subtype": "error_during_execution", "is_error": True,
        "result": "", "session_id": "sess-real", "num_turns": 4,
        "usage": {"input_tokens": 30, "output_tokens": 12},
        "modelUsage": {"claude-sonnet-5": {"inputTokens": 30, "outputTokens": 12}},
    }
    event.update(overrides)
    return event


class Test시간초과_부분출력:
    def test_코덱스_부분출력의_스레드와_토큰을_싣는다(self, tmp_path: Path) -> None:
        engine = 명령고정코덱스(_profile(tmp_path, {"type": "codex", "binary": "codex", "model": "m"}), SETTINGS)
        부분 = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-real"}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 9}}),
        ])

        resp = _timeout_runner(부분).run(engine, _request())

        assert resp.ok is False
        assert resp.failure_reason == "timeout"
        assert resp.session_id == "th-real"
        assert resp.usage is not None and resp.usage.input_tokens == 50

    def test_클로드_result_가_있으면_세션과_토큰을_싣는다(self, tmp_path: Path) -> None:
        engine = 명령고정클로드(_profile(tmp_path, {"type": "claude", "binary": "claude", "model": "m"}), SETTINGS)

        resp = _timeout_runner(json.dumps(_claude_result())).run(engine, _request())

        assert resp.failure_reason == "timeout"
        assert resp.session_id == "sess-real"
        assert resp.usage is not None and resp.usage.output_tokens == 12
        assert resp.turns == 4
        assert resp.model_usage is not None and "claude-sonnet-5" in resp.model_usage

    def test_본문과_실패_사유는_시간초과_그대로다(self, tmp_path: Path) -> None:
        engine = 명령고정클로드(_profile(tmp_path, {"type": "claude", "binary": "claude", "model": "m"}), SETTINGS)

        resp = _timeout_runner(json.dumps(_claude_result(result="중간 답"))).run(engine, _request())

        assert resp.ok is False
        assert "시간이 오래 걸려" in resp.body
        assert resp.failure_detail.timeout_sec is not None

    def test_파서가_예외를_내도_시간초과_응답은_나온다(self, tmp_path: Path) -> None:
        class 터지는코덱스(명령고정코덱스):
            def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
                raise ValueError("깨진 출력")

        engine = 터지는코덱스(_profile(tmp_path, {"type": "codex", "binary": "codex", "model": "m"}), SETTINGS)

        resp = _timeout_runner("{깨짐").run(engine, _request())

        assert resp.failure_reason == "timeout"
        assert resp.session_id is None
        assert resp.usage is None

    def test_출력이_없으면_파서를_부르지_않는다(self, tmp_path: Path) -> None:
        불린: list[str] = []

        class 기록코덱스(명령고정코덱스):
            def parse(self, stdout: str, stderr: str, returncode: int) -> EngineResponse:
                불린.append(stdout)
                return super().parse(stdout, stderr, returncode)

        engine = 기록코덱스(_profile(tmp_path, {"type": "codex", "binary": "codex", "model": "m"}), SETTINGS)

        resp = _timeout_runner("").run(engine, _request())

        assert resp.failure_reason == "timeout"
        assert 불린 == []


class Test클로드_비정상종료:
    def _engine(self, tmp_path: Path) -> ClaudeEngine:
        return ClaudeEngine(_profile(tmp_path, {"type": "claude", "binary": "claude", "model": "m"}), SETTINGS)

    def test_result_이벤트의_세션과_토큰을_싣는다(self, tmp_path: Path) -> None:
        resp = self._engine(tmp_path).parse(json.dumps(_claude_result()), "", 1)

        assert resp.failure_reason == "nonzero_exit"
        assert resp.session_id == "sess-real"
        assert isinstance(resp.usage, Usage)
        assert (resp.usage.input_tokens, resp.usage.output_tokens) == (30, 12)
        assert resp.turns == 4

    def test_거부도_세션과_토큰을_싣는다(self, tmp_path: Path) -> None:
        event = _claude_result(result="safeguards flagged this message. Details: [cyber_harm]")

        resp = self._engine(tmp_path).parse(json.dumps(event), "", 1)

        assert resp.failure_reason == "model_refusal"
        assert resp.session_id == "sess-real"
        assert resp.usage is not None and resp.usage.input_tokens == 30

    def test_result_가_없으면_비워_둔다(self, tmp_path: Path) -> None:
        resp = self._engine(tmp_path).parse("죽었다", "", 1)

        assert resp.failure_reason == "nonzero_exit"
        assert resp.session_id is None
        assert resp.usage is None


class Test출력수집_잘림:
    def test_잘린_수집은_응답_raw_에_표식을_남긴다(self, tmp_path: Path) -> None:
        engine = 명령고정코덱스(_profile(tmp_path, {"type": "codex", "binary": "codex", "model": "m"}), SETTINGS)
        출력 = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "답"}}),
        ])

        def fake_subprocess(cmd, cwd, timeout, env=None, on_stdout_line=None):
            return StreamedProcess(cmd, 0, 출력, "", output_truncated=True)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        resp = runner.run(engine, _request())

        assert resp.raw.get(OUTPUT_TRUNCATED_RAW_KEY) is True

    def test_제때_끝난_수집에는_표식이_없다(self, tmp_path: Path) -> None:
        engine = 명령고정코덱스(_profile(tmp_path, {"type": "codex", "binary": "codex", "model": "m"}), SETTINGS)
        출력 = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "답"}})

        def fake_subprocess(cmd, cwd, timeout, env=None, on_stdout_line=None):
            return StreamedProcess(cmd, 0, 출력, "", output_truncated=False)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_subprocess, environment_policy=통과정책())
        resp = runner.run(engine, _request())

        assert OUTPUT_TRUNCATED_RAW_KEY not in resp.raw
