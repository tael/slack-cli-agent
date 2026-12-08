"""Cross-engine contract — every Engine implementation must produce the same
observable behavior. Add a new engine by adding one EngineFixture to
ENGINE_FIXTURES; every test in this module runs against it automatically.
"""

from __future__ import annotations

import json
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from slack_cli_agent.auth.policy import DEFAULT_EFFORT, EFFORT_LEVELS
from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.engine.base import Engine, EngineRequest, Usage
from slack_cli_agent.engine.capability import ToolRestriction
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine
from slack_cli_agent.engine.runner import EngineRunner
from slack_cli_agent.engine.tool_selection import ToolSelection

SETTINGS = RuntimeSettings()


def _profile(primary: dict[str, Any], fallback: dict[str, Any] | None, tmp_path: Path) -> Profile:
    data: dict[str, Any] = {
        "name": "contract",
        "primary_engine": primary,
        "owner_user_id": "U1",
        "troubleshoot_channel": "C1",
        "state_dir": str(tmp_path / "state"),
    }
    if fallback:
        data["fallback_engine"] = fallback
    return Profile.from_dict(data)


class EngineFixture(NamedTuple):
    id: str
    engine_class: type[Engine]
    configured_profile: Callable[[Path], Profile]
    unconfigured_profile: Callable[[Path], Profile]
    resend_system_prompt_on_resume: bool
    # A token that must be present in the command when resume=True and absent
    # when resume=False (e.g. "--resume" for claude, "resume" for codex).
    resume_token: str
    native_usage: dict[str, Any]
    expected_usage: Usage
    build_stdout: Callable[[dict[str, Any]], tuple[str, str, int]]


def _claude_configured(tmp_path: Path) -> Profile:
    return _profile({"type": "claude", "binary": "claude", "model": "claude-sonnet-5"}, None, tmp_path)


def _claude_unconfigured(tmp_path: Path) -> Profile:
    return _profile({"type": "codex", "binary": "codex", "model": "gpt-5.6-sol"}, None, tmp_path)


def _codex_configured(tmp_path: Path) -> Profile:
    return _profile(
        {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
        {"type": "codex", "binary": "codex", "model": "gpt-5.6-sol", "options": {}},
        tmp_path,
    )


def _codex_unconfigured(tmp_path: Path) -> Profile:
    return _profile({"type": "claude", "binary": "claude", "model": "claude-sonnet-5"}, None, tmp_path)


def _gemini_configured(tmp_path: Path) -> Profile:
    return _profile(
        {"type": "claude", "binary": "claude", "model": "claude-sonnet-5"},
        {"type": "gemini", "binary": "agy", "model": "gemini-3.8-flash", "options": {}},
        tmp_path,
    )


def _gemini_unconfigured(tmp_path: Path) -> Profile:
    return _profile({"type": "claude", "binary": "claude", "model": "claude-sonnet-5"}, None, tmp_path)


def _claude_stdout(usage: dict[str, Any]) -> tuple[str, str, int]:
    payload = {
        "result": "답변 본문", "session_id": "s1", "model": "claude-sonnet-5",
        "num_turns": 1, "usage": usage, "is_error": False,
    }
    return json.dumps(payload), "", 0


def _codex_stdout(usage: dict[str, Any]) -> tuple[str, str, int]:
    lines = [
        json.dumps({"type": "thread.started", "thread_id": "th-1"}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "코덱스 답변"}}),
        json.dumps({"type": "turn.completed", "usage": usage}),
    ]
    return "\n".join(lines), "", 0


def _gemini_stdout(usage: dict[str, Any]) -> tuple[str, str, int]:
    payload = {
        "conversation_id": "conv-1", "status": "SUCCESS", "response": "제미나이 답변",
        "error": "", "duration_seconds": 1.2, "num_turns": 1, "usage": usage,
    }
    return json.dumps(payload), "", 0


ENGINE_FIXTURES: list[EngineFixture] = [
    EngineFixture(
        id="claude",
        engine_class=ClaudeEngine,
        configured_profile=_claude_configured,
        unconfigured_profile=_claude_unconfigured,
        resend_system_prompt_on_resume=True,
        resume_token="--resume",
        native_usage={
            "input_tokens": 10, "output_tokens": 20,
            "cache_creation_input_tokens": 3, "cache_read_input_tokens": 4,
        },
        expected_usage=Usage(input_tokens=10, output_tokens=20, cache_creation_tokens=3, cache_read_tokens=4),
        build_stdout=_claude_stdout,
    ),
    EngineFixture(
        id="codex",
        engine_class=CodexEngine,
        configured_profile=_codex_configured,
        unconfigured_profile=_codex_unconfigured,
        # developer_instructions is pinned to the first turn: the CLI ignores a
        # new value on resume. So codex carries this turn's
        # instructions in the prompt instead, like gemini.
        resend_system_prompt_on_resume=True,
        resume_token="resume",
        native_usage={"input_tokens": 5, "output_tokens": 6},
        expected_usage=Usage(
            input_tokens=5, output_tokens=6,
            unavailable=frozenset({"cache_creation_tokens", "cache_read_tokens"}),
        ),
        build_stdout=_codex_stdout,
    ),
    EngineFixture(
        id="gemini",
        engine_class=GeminiEngine,
        configured_profile=_gemini_configured,
        unconfigured_profile=_gemini_unconfigured,
        # No pinned-system-prompt mechanism exists at all (unlike Codex's
        # first-turn-only pin), so the prompt is rebuilt with the system
        # prompt prefixed on every turn, resumed or not.
        resend_system_prompt_on_resume=True,
        resume_token="--conversation",
        native_usage={
            "input_tokens": 7, "output_tokens": 9, "thinking_tokens": 11,
            "cache_read_tokens": 3, "total_tokens": 30,
        },
        expected_usage=Usage(
            input_tokens=7, output_tokens=9, cache_creation_tokens=0, cache_read_tokens=3,
            unavailable=frozenset({"cache_creation_tokens"}),
        ),
        build_stdout=_gemini_stdout,
    ),
]


def _fixture_params() -> list[Any]:
    return [pytest.param(fx, id=fx.id) for fx in ENGINE_FIXTURES]


def _request(**overrides: Any) -> EngineRequest:
    base: dict[str, Any] = {
        "prompt": "안녕",
        "system_prompt": "시스템 지침",
        "session_id": "11111111-1111-1111-1111-111111111111",
        "resume": False,
        "model": "engine-model-x",
        "effort": "medium",
        "workdir": Path("/tmp/contract-work"),
        "readable_dirs": (Path("/tmp/read-a"), Path("/tmp/read-b")),
        "tools": ToolSelection.allow(["Read", "Grep"]),
        "trust_level": TrustLevel.GENERAL,
    }
    base.update(overrides)
    return EngineRequest(**base)


def _joined(cmd: list[str]) -> str:
    # Keep token boundaries so substring checks can't false-match across tokens.
    return "\x1f".join(cmd)


class _FakeCompleted:
    def __init__(self, stdout: str, stderr: str, returncode: int) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


@pytest.mark.parametrize("fx", _fixture_params())
class TestEngineContract:
    def test_the_login_expiry_phrase_and_guidance_are_supplied(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        assert engine.AUTH_FAILURE_MARKERS, fx.id
        assert "로그인" in engine.AUTH_FAILURE_NOTE, fx.id

    def test_resumption_flag_actually_makes_different_command(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        cmd_new = engine.build_command(_request(resume=False))
        cmd_resume = engine.build_command(_request(resume=True))
        assert cmd_new != cmd_resume

    def test_resumption_session_puts_session_id_in_command(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(_request(resume=True, session_id="고유-세션-id-값"))
        assert "고유-세션-id-값" in _joined(cmd)

    def test_resumption_only_token_appears_only_on_resume(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        cmd_new = engine.build_command(_request(resume=False))
        cmd_resume = engine.build_command(_request(resume=True))
        assert fx.resume_token in cmd_resume
        assert fx.resume_token not in cmd_new

    def test_system_prompt_goes_into_new_session_command(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(_request(resume=False, system_prompt="고유한-지침-문구"))
        assert "고유한-지침-문구" in _joined(cmd)

    def test_whether_resumption_session_system_prompt_is_reflected_follows_engine_design(
        self, fx: EngineFixture, tmp_path: Path
    ) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(_request(resume=True, system_prompt="고유한-지침-문구"))
        assert ("고유한-지침-문구" in _joined(cmd)) == fx.resend_system_prompt_on_resume

    def test_system_guideline_of_resumption_turn_is_that_turns_value(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        earlier_turn = engine.build_command(_request(resume=True, system_prompt="앞턴-지침-문구"))
        later_turn = engine.build_command(_request(resume=True, system_prompt="뒤턴-지침-문구"))
        assert "뒤턴-지침-문구" in _joined(later_turn)
        assert "앞턴-지침-문구" not in _joined(later_turn)
        assert earlier_turn != later_turn

    def test_executor_passes_working_directory_as_is(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        seen: dict[str, Any] = {}

        def fake_run(cmd: list[str], cwd: str, timeout: float, **_: Any) -> _FakeCompleted:
            seen["cwd"] = cwd
            return _FakeCompleted(*fx.build_stdout(fx.native_usage))

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_run)
        workdir = tmp_path / "workdir-반영-확인"
        runner.run(engine, _request(workdir=workdir))
        assert seen["cwd"] == str(workdir)

    def test_read_allowed_path_is_reflected_in_command(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        dirs = (Path("/tmp/read-only-a-고유"), Path("/tmp/read-only-b-고유"))
        cmd = engine.build_command(_request(resume=False, readable_dirs=dirs))
        joined = _joined(cmd)
        assert "/tmp/read-only-a-고유" in joined
        assert "/tmp/read-only-b-고유" in joined

    def test_the_model_is_reflected_in_the_command(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        cmd = engine.build_command(_request(model="고유-모델-이름-9"))
        assert "고유-모델-이름-9" in _joined(cmd)

    def test_effort_reflected_in_command(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        value = engine.supported_efforts[-1]
        cmd = engine.build_command(_request(effort=value))
        assert value in _joined(cmd)

    def test_valid_value_in_command_even_when_effort_empty(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        assert engine.resolve_effort(_request(effort="")) == DEFAULT_EFFORT
        assert DEFAULT_EFFORT in _joined(engine.build_command(_request(effort="")))

    def test_an_effort_it_cannot_accept_drops_to_a_value_that_engine_accepts(
        self, fx: EngineFixture, tmp_path: Path
    ) -> None:
        """The top ladder value is rejected by some engines (agy rejects xhigh), yet the
        command must still carry a value that engine accepts.
        """
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        for value in (*EFFORT_LEVELS, "사다리에-없는-값"):
            resolved = engine.resolve_effort(_request(effort=value))
            assert resolved in engine.supported_efforts, f"{fx.id}: {value}"
            assert resolved in _joined(engine.build_command(_request(effort=value)))

    def test_usage_mapping_from_engine_specific_output(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
        stdout, stderr, returncode = fx.build_stdout(fx.native_usage)
        resp = engine.parse(stdout, stderr, returncode)
        assert resp.usage == fx.expected_usage

    def test_response_carries_name_of_engine_that_ran(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)

        def fake_run(cmd: list[str], cwd: str, timeout: float, **_: Any) -> _FakeCompleted:
            return _FakeCompleted(*fx.build_stdout(fx.native_usage))

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_run)
        assert runner.run(engine, _request()).engine == engine.name

    def test_timed_out_response_also_carries_engine_name(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)

        def fake_run(cmd: list[str], cwd: str, timeout: float, **_: Any) -> _FakeCompleted:
            raise subprocess.TimeoutExpired(cmd, timeout)

        runner = EngineRunner(SETTINGS, subprocess_runner=fake_run)
        assert runner.run(engine, _request()).engine == engine.name

    def test_insufficient_config_is_configerror(self, fx: EngineFixture, tmp_path: Path) -> None:
        engine = fx.engine_class(fx.unconfigured_profile(tmp_path), SETTINGS)
        with pytest.raises(ConfigError):
            engine.build_command(_request())


@pytest.mark.parametrize("fx", _fixture_params())
def test_allowed_tool_list_is_reflected_in_the_command(fx: EngineFixture, tmp_path: Path) -> None:
    """claude closes the tool set with --tools; codex and gemini have no such flag and only carry it in prompt text."""
    engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
    cmd = engine.build_command(_request(tools=ToolSelection.allow(["전용도구A", "전용도구B"])))
    joined = _joined(cmd)
    assert "전용도구A" in joined
    assert "전용도구B" in joined


@pytest.mark.parametrize("fx", _fixture_params())
def test_allowlist_is_either_enforced_or_carried_as_phrase(fx: EngineFixture, tmp_path: Path) -> None:
    """Seeing a name in the command cannot tell enforcement from notice.

    An engine that really closes the tool set does not carry the wording (it would
    say the same constraint twice and add bytes). An engine that cannot close it
    must carry it, or the allowlist reaches the model in no form.
    """
    engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
    request = _request(tools=ToolSelection.allow(["전용도구A", "전용도구B"]))
    note = engine.tool_allow_note(request)
    enforces = engine.capabilities_for(request).tool_restriction is ToolRestriction.EXACT_ALLOWLIST
    assert enforces is (note == "")
    if note:
        assert note in _joined(engine.build_command(request))


@pytest.mark.parametrize("fx", _fixture_params())
def test_a_prompt_starting_with_a_hyphen_is_not_read_as_a_flag(
    fx: EngineFixture, tmp_path: Path
) -> None:
    """A prompt starting with "--" is parsed as a CLI flag unless "--" precedes it or it sits in a value slot."""
    engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
    prompt = "--version 이라는 말은 빼고 답하라"
    cmd = engine.build_command(_request(prompt=prompt))

    # Some engines prepend the system instruction to the prompt, so it is not an exact match.
    carrier = next(i for i, arg in enumerate(cmd) if prompt in arg)
    assert carrier > 0, "프롬프트가 명령의 첫 인자로 들어갔다"
    assert cmd[carrier - 1] in ("--", "-p"), (
        f"{fx.id}: 프롬프트 앞이 {cmd[carrier - 1]!r} 이다. "
        "하이픈으로 시작하는 프롬프트가 플래그로 읽힌다"
    )


@pytest.mark.parametrize("fx", _fixture_params())
def test_new_session_id_is_form_that_cli_accepts(fx: EngineFixture, tmp_path: Path) -> None:
    """All three CLIs require a hyphenated UUID; claude rejects 32 hex chars without hyphens."""
    engine = fx.engine_class(fx.configured_profile(tmp_path), SETTINGS)
    session_id = engine.new_session_id()
    assert uuid.UUID(session_id)
    assert str(uuid.UUID(session_id)) == session_id
