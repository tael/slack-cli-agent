"""Covers what the contract test does not: model/effort normalization mapping,
single-JSON-object parsing with status decisions, and settings.json writes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.auth.principal import TrustLevel
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.config.settings import RuntimeSettings
from slack_cli_agent.engine.base import UNTRUSTED_INPUT_MARK, EngineRequest
from slack_cli_agent.engine.capability import InstructionBoundary
from slack_cli_agent.engine.gemini import TRUNCATION_NOTICE, GeminiEngine
from slack_cli_agent.engine.tool_selection import ToolSelection


def _profile(tmp_path: Path, home_dir: Path | None = None) -> Profile:
    primary: dict[str, object] = {"type": "gemini", "binary": "agy", "model": "gemini-3.8-flash"}
    if home_dir is not None:
        primary["home_dir"] = str(home_dir)
    return Profile.from_dict({
        "name": "gemini-test",
        "primary_engine": primary,
        "state_dir": str(tmp_path / "state"),
    })


def _engine(tmp_path: Path, home_dir: Path | None = None) -> GeminiEngine:
    return GeminiEngine(_profile(tmp_path, home_dir), RuntimeSettings())


def _request(**overrides: object) -> EngineRequest:
    base: dict[str, Any] = {
        "prompt": "안녕",
        "system_prompt": "시스템 지침",
        "session_id": "11111111-1111-1111-1111-111111111111",
        "resume": False,
        "model": "gemini-3.8-flash",
        "effort": "medium",
        "workdir": Path("/tmp/gemini-work"),
        "readable_dirs": (),
        "tools": ToolSelection.unrestricted(),
        "trust_level": TrustLevel.GENERAL,
    }
    base.update(overrides)
    return EngineRequest(**base)


def _joined(cmd: list[str]) -> str:
    return "\x1f".join(cmd)


class TestModelAndEffortNormalization:
    def test_a_model_with_a_suffix_splits_into_the_default_name_and_effort(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        cmd = engine.build_command(_request(model="gemini-3.8-flash-medium", effort=""))
        joined = _joined(cmd)
        assert "gemini-3.8-flash-medium" not in joined
        idx = cmd.index("--model")
        assert cmd[idx + 1] == "gemini-3.8-flash"
        eidx = cmd.index("--effort")
        assert cmd[eidx + 1] == "medium"

    def test_profile_effort_takes_priority_over_the_suffix(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        cmd = engine.build_command(_request(model="gemini-3.8-flash-low", effort="high"))
        eidx = cmd.index("--effort")
        assert cmd[eidx + 1] == "high"

    def test_a_model_without_a_suffix_is_used_as_is(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        cmd = engine.build_command(_request(model="gemini-3.1-pro", effort="low"))
        idx = cmd.index("--model")
        assert cmd[idx + 1] == "gemini-3.1-pro"

    def test_xhigh_is_lowered_to_high(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        cmd = engine.build_command(_request(effort="xhigh"))
        eidx = cmd.index("--effort")
        assert cmd[eidx + 1] == "high"

    def test_max_is_lowered_to_high(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        cmd = engine.build_command(_request(effort="max"))
        eidx = cmd.index("--effort")
        assert cmd[eidx + 1] == "high"

    def test_empty_effort_falls_to_medium(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        cmd = engine.build_command(_request(model="gemini-3.1-pro", effort=""))
        eidx = cmd.index("--effort")
        assert cmd[eidx + 1] == "medium"

    def test_valid_effort_passes_through_unchanged(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        for value in ("low", "medium", "high"):
            cmd = engine.build_command(_request(effort=value))
            eidx = cmd.index("--effort")
            assert cmd[eidx + 1] == value


class TestArgumentOrder:
    def test_p_is_right_before_the_last_token_of_the_command(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        cmd = engine.build_command(_request())
        assert cmd[-2] == "-p"

    def test_system_prompt_is_prepended_to_the_prompt(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        cmd = engine.build_command(_request(system_prompt="지침-X", prompt="본문-Y"))
        prompt_arg = cmd[-1]
        assert prompt_arg.index("지침-X") < prompt_arg.index("본문-Y")

    def test_untrusted_input_gets_boundary_mark_in_front(self, tmp_path: Path) -> None:
        """agy has no system-prompt flag, so instructions and input share one string."""
        engine = _engine(tmp_path)
        cmd = engine.build_command(_request(system_prompt="지침-X", prompt="본문-Y"))
        prompt_arg = cmd[-1]
        assert prompt_arg.index("지침-X") < prompt_arg.index(UNTRUSTED_INPUT_MARK)
        assert prompt_arg.index(UNTRUSTED_INPUT_MARK) < prompt_arg.index("본문-Y")

    def test_capability_says_the_boundary_is_display_only(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        assert engine.capabilities.instruction_boundary is InstructionBoundary.PROMPT_ONLY

    def test_dangerously_skip_permissions_included(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        cmd = engine.build_command(_request())
        assert "--dangerously-skip-permissions" in cmd

    def test_print_timeout_is_shorter_than_the_executor_restriction(self, tmp_path: Path) -> None:
        """Leaves time for agy to write a partial answer after the limit hits."""
        settings = RuntimeSettings(request_timeout_sec=120)
        engine = GeminiEngine(_profile(tmp_path), settings)
        cmd = engine.build_command(_request())
        idx = cmd.index("--print-timeout")
        assert cmd[idx + 1] == f"{120 - int(GeminiEngine.PRINT_TIMEOUT_MARGIN_SEC)}s"

    @pytest.mark.parametrize("restriction", [1, 3, 5, 15])
    def test_positive_value_given_when_limit_is_shorter_than_margin(self, tmp_path: Path, restriction: int) -> None:
        """A timeout of 0s means "no limit" in agy, the opposite. In this range the CLI is
        not guaranteed to finish first and the runner kills it, which is still better
        than unlimited."""
        settings = RuntimeSettings(request_timeout_sec=restriction)
        engine = GeminiEngine(_profile(tmp_path), settings)
        cmd = engine.build_command(_request())
        idx = cmd.index("--print-timeout")
        assert cmd[idx + 1] == "1s"


class TestParse:
    def test_status_success_is_ok(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        payload = {
            "conversation_id": "conv-1", "status": "SUCCESS", "response": "답변 본문",
            "error": "", "duration_seconds": 1.5, "num_turns": 2,
            "usage": {"input_tokens": 1, "output_tokens": 2, "thinking_tokens": 3,
                      "cache_read_tokens": 0, "total_tokens": 3},
        }
        resp = engine.parse(json.dumps(payload, ensure_ascii=False), "", 0)
        assert resp.ok
        assert resp.body == "답변 본문"
        assert resp.session_id == "conv-1"
        assert resp.turns == 2

    def test_exit_code_0_with_status_other_than_success_is_a_failure(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        payload = {
            "conversation_id": "", "status": "ERROR", "response": "",
            "error": "permission denied", "duration_seconds": 0, "num_turns": 0,
            "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0,
                      "cache_read_tokens": 0, "total_tokens": 0},
        }
        resp = engine.parse(json.dumps(payload, ensure_ascii=False), "", 0)
        assert not resp.ok
        assert resp.failure_reason == "is_error"

    def test_json_is_read_as_is_even_with_exit_code_1(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        payload = {
            "conversation_id": "", "status": "ERROR", "response": "",
            "error": "invalid --effort \"xhigh\"", "duration_seconds": 0, "num_turns": 0,
            "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0,
                      "cache_read_tokens": 0, "total_tokens": 0},
        }
        resp = engine.parse(json.dumps(payload, ensure_ascii=False), "stderr 문구", 1)
        assert not resp.ok
        assert resp.failure_reason == "is_error"

    def test_invalid_json_is_bad_json(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        resp = engine.parse("이건 JSON 이 아니다", "", 0)
        assert not resp.ok
        assert resp.failure_reason == "bad_json"

    def test_empty_response_is_empty_response(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        payload = {
            "conversation_id": "conv-2", "status": "SUCCESS", "response": "",
            "error": "", "duration_seconds": 0.1, "num_turns": 1,
            "usage": {"input_tokens": 1, "output_tokens": 0, "thinking_tokens": 0,
                      "cache_read_tokens": 0, "total_tokens": 1},
        }
        resp = engine.parse(json.dumps(payload, ensure_ascii=False), "", 0)
        assert not resp.ok
        assert resp.failure_reason == "empty_response"

    def test_thinking_tokens_of_usage_remain_in_raw(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        payload = {
            "conversation_id": "conv-3", "status": "SUCCESS", "response": "답변",
            "error": "", "duration_seconds": 1.0, "num_turns": 1,
            "usage": {"input_tokens": 1, "output_tokens": 2, "thinking_tokens": 77,
                      "cache_read_tokens": 0, "total_tokens": 3},
        }
        resp = engine.parse(json.dumps(payload, ensure_ascii=False), "", 0)
        assert resp.raw["usage"]["thinking_tokens"] == 77
        assert resp.usage is not None
        assert resp.usage.cache_creation_tokens == 0

    def test_cache_read_tokens_moved_to_common_vocabulary(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        payload = {
            "conversation_id": "conv-4", "status": "SUCCESS", "response": "답변",
            "error": "", "duration_seconds": 1.0, "num_turns": 1,
            "usage": {"input_tokens": 1, "output_tokens": 2, "thinking_tokens": 0,
                      "cache_read_tokens": 9, "total_tokens": 12},
        }
        resp = engine.parse(json.dumps(payload, ensure_ascii=False), "", 0)
        assert resp.usage is not None
        assert resp.usage.cache_read_tokens == 9


QUOTA_FIXTURE = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "gemini_quota_exhausted.json").read_text(
        encoding="utf-8"
    )
)
QUOTA_SENTENCE = "Individual quota reached."


def _result_stdout(**payload: Any) -> str:
    base: dict[str, Any] = {
        "conversation_id": "c", "status": "ERROR", "response": "", "error": "",
        "duration_seconds": 0, "num_turns": 1,
        "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0,
                  "cache_read_tokens": 0, "total_tokens": 0},
    }
    base.update(payload)
    return json.dumps({"event": "result", "result": base}, ensure_ascii=False)


def _agy_error(**fields: Any) -> str:
    body = {"short_error": "x", "status": "RESOURCE_EXHAUSTED", "error_code": 429}
    body.update(fields)
    return "AGY_ERROR: " + json.dumps(body) + "\n"


class TestDetectUsageLimit:
    def test_recorded_quota_failure_is_a_usage_limit_by_status_code(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        resp = engine.parse(QUOTA_FIXTURE["stdout"], QUOTA_FIXTURE["stderr"], QUOTA_FIXTURE["returncode"])
        limit = engine.detect_usage_limit(resp)
        assert limit is not None
        assert limit.source == "status_code"
        assert limit.detail.startswith(QUOTA_SENTENCE)
        assert not resp.ok
        assert resp.failure_reason == "usage_limit"
        assert resp.user_facing
        assert limit.detail in resp.body

    def test_phrase_without_agy_error_line_is_a_hint(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        stdout = _result_stdout(error="Individual quota reached. Resets in 1h.")
        resp = engine.parse(stdout, "error: something\n", 1)
        limit = engine.detect_usage_limit(resp)
        assert limit is not None
        assert limit.source == "hint"
        assert resp.failure_reason == "usage_limit"

    def test_hint_matches_case_insensitively(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        resp = engine.parse(_result_stdout(error="INDIVIDUAL QUOTA REACHED"), "", 1)
        assert engine.detect_usage_limit(resp) is not None

    def test_general_error_is_not_a_limit(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        resp = engine.parse(_result_stdout(error="model overloaded"), "error: model overloaded\n", 1)
        assert engine.detect_usage_limit(resp) is None
        assert resp.failure_reason == "is_error"
        assert not resp.user_facing

    def test_phrase_in_a_successful_answer_is_not_a_limit(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        stdout = _result_stdout(
            status="SUCCESS", response="Individual quota reached 는 한도 문구입니다.",
        )
        resp = engine.parse(stdout, "", 0)
        assert resp.ok
        assert engine.detect_usage_limit(resp) is None

    def test_other_http_status_is_not_a_limit_even_with_the_phrase(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        stderr = _agy_error(status="INTERNAL", error_code=500)
        resp = engine.parse(_result_stdout(error=QUOTA_SENTENCE), stderr, 1)
        assert engine.detect_usage_limit(resp) is None

    def test_resource_exhausted_without_the_prefix_is_not_read(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        stderr = 'note: {"status":"RESOURCE_EXHAUSTED","error_code":429}\n'
        resp = engine.parse(_result_stdout(error="model overloaded"), stderr, 1)
        assert engine.detect_usage_limit(resp) is None

    def test_status_alone_is_enough_without_the_code(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        stderr = 'AGY_ERROR: {"status":"RESOURCE_EXHAUSTED"}\n'
        resp = engine.parse(_result_stdout(error="x"), stderr, 1)
        assert engine.detect_usage_limit(resp) is not None

    def test_detail_falls_back_to_short_error_when_the_event_has_no_error(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        stderr = _agy_error(short_error="RESOURCE_EXHAUSTED (code 429)")
        resp = engine.parse(_result_stdout(error=""), stderr, 1)
        limit = engine.detect_usage_limit(resp)
        assert limit is not None
        assert limit.detail == "RESOURCE_EXHAUSTED (code 429)"

    def test_quota_line_on_stderr_alone_is_a_usage_limit(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        resp = engine.parse("", _agy_error(short_error="RESOURCE_EXHAUSTED (code 429)"), 3)
        assert resp.failure_reason == "usage_limit"
        assert resp.user_facing
        assert engine.detect_usage_limit(resp) is not None

    def test_unreadable_output_without_the_line_stays_bad_json(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        resp = engine.parse("", "boom\n", 1)
        assert resp.failure_reason == "bad_json"
        assert engine.detect_usage_limit(resp) is None


class TestSessionId:
    def test_new_session_id_is_a_string(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        sid = engine.new_session_id()
        assert isinstance(sid, str) and sid

    def test_session_id_from_returns_conversation_id(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)
        payload = {
            "conversation_id": "conv-9", "status": "SUCCESS", "response": "답",
            "error": "", "duration_seconds": 0.1, "num_turns": 1,
            "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0,
                      "cache_read_tokens": 0, "total_tokens": 0},
        }
        resp = engine.parse(json.dumps(payload, ensure_ascii=False), "", 0)
        assert engine.session_id_from(resp) == "conv-9"


class TestSettingsFile:
    def test_with_home_dir_writes_settings_json_as_full_allowance(self, tmp_path: Path) -> None:
        home = tmp_path / "bot-home"
        engine = _engine(tmp_path, home_dir=home)
        engine.prepare(_request())

        settings_path = home / ".gemini" / "antigravity-cli" / "settings.json"
        assert settings_path.is_file()
        data = json.loads(settings_path.read_text(encoding="utf-8"))
        assert data["allowNonWorkspaceAccess"] is True
        assert data["permissions"]["allow"] == ["*"]
        assert data["permissions"]["deny"] == []
        assert data["permissions"]["ask"] == []

    def test_without_home_dir_no_file_is_written(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path, home_dir=None)
        engine.prepare(_request())
        assert not (tmp_path / ".gemini").exists()


class TestSettingsWriteIsNotDestructive:
    """agy's settings.json also holds other values (color scheme, editor,
    modelProvider). Change only our key and keep the rest."""

    def test_existing_config_key_remains(self, tmp_path: Path) -> None:
        home = tmp_path / "gemini-home"
        path = home / ".gemini" / "antigravity-cli" / "settings.json"
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"colorScheme": "dark", "modelProvider": "gemini"}),
            encoding="utf-8",
        )
        engine = _engine(tmp_path, home_dir=home)

        engine.prepare(_request())

        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["colorScheme"] == "dark"
        assert data["modelProvider"] == "gemini"
        assert data["allowNonWorkspaceAccess"] is True
        assert data["permissions"]["allow"] == ["*"]

    def test_a_broken_config_file_still_uses_full_allowance(self, tmp_path: Path) -> None:
        home = tmp_path / "gemini-home"
        path = home / ".gemini" / "antigravity-cli" / "settings.json"
        path.parent.mkdir(parents=True)
        path.write_text("{ 깨진 json", encoding="utf-8")
        engine = _engine(tmp_path, home_dir=home)

        engine.prepare(_request())

        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["permissions"]["allow"] == ["*"]


class TestBuildCommandHasNoSideEffect:
    """Building the command and writing the file are different things. Contract
    tests call only build_command(), so writing the file there would make the test
    touch the disk."""

    def test_build_command_writes_no_file(self, tmp_path: Path) -> None:
        home = tmp_path / "gemini-home"
        engine = _engine(tmp_path, home_dir=home)

        engine.build_command(_request())

        assert not (home / ".gemini").exists()

    def test_executor_calls_prepare(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.runner import EngineRunner

        home = tmp_path / "gemini-home"
        engine = _engine(tmp_path, home_dir=home)

        class _Completed:
            stdout = json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": "답"})
            stderr = ""
            returncode = 0

        def fake_run(cmd: list[str], cwd: str, timeout: float, **_: object) -> _Completed:
            return _Completed()

        runner = EngineRunner(RuntimeSettings(), subprocess_runner=fake_run)
        runner.run(engine, _request())

        path = home / ".gemini" / "antigravity-cli" / "settings.json"
        assert path.is_file()


class TestKeychainLink:
    """An isolated HOME has no Library/Keychains, so the default keychain is not found
    and a dialog appears on every token refresh; link the real keychain path.
    """

    def test_links_real_keychain_path_into_isolated_home(self, tmp_path: Path) -> None:
        real = Path.home() / "Library" / "Keychains"
        real.mkdir(parents=True, exist_ok=True)
        home = tmp_path / "bot-home"

        _engine(tmp_path, home_dir=home).prepare(_request())

        link = home / "Library" / "Keychains"
        assert link.is_symlink()
        assert link.resolve() == real.resolve()

    def test_does_not_link_when_the_home_is_the_actual_home(self, tmp_path: Path) -> None:
        real = Path.home() / "Library" / "Keychains"
        real.mkdir(parents=True, exist_ok=True)

        _engine(tmp_path, home_dir=Path.home()).prepare(_request())

        assert not (Path.home() / "Library" / "Keychains").is_symlink()

    def test_does_not_touch_when_actual_directory_already_exists(self, tmp_path: Path) -> None:
        (Path.home() / "Library" / "Keychains").mkdir(parents=True, exist_ok=True)
        home = tmp_path / "bot-home"
        existing = home / "Library" / "Keychains"
        existing.mkdir(parents=True)
        (existing / "login.keychain-db").write_text("실물", encoding="utf-8")

        _engine(tmp_path, home_dir=home).prepare(_request())

        assert not existing.is_symlink()
        assert (existing / "login.keychain-db").read_text(encoding="utf-8") == "실물"


class TestSettingsFileNotWrittenIfNothingToChange:
    """prepare must not rewrite settings.json when nothing changed; overlapping runs
    sharing a home would overwrite each other's file.
    """

    def test_the_second_prepare_does_not_rewrite_settings_json(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        engine = _engine(tmp_path, home_dir=home)
        engine.prepare(_request())
        path = home / ".gemini" / "antigravity-cli" / "settings.json"
        before = path.stat().st_mtime_ns

        engine.prepare(_request())

        assert path.stat().st_mtime_ns == before

    def test_rewrites_when_the_value_changes(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        engine = _engine(tmp_path, home_dir=home)
        engine.prepare(_request())
        path = home / ".gemini" / "antigravity-cli" / "settings.json"
        existing = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({"colorScheme": "dark"}), encoding="utf-8")

        engine.prepare(_request())

        new_item = json.loads(path.read_text(encoding="utf-8"))
        assert new_item["colorScheme"] == "dark"
        for key, value in existing.items():
            assert new_item[key] == value

    def test_the_second_prepare_does_not_rewrite_the_mcp_config(self, tmp_path: Path) -> None:
        workdir = tmp_path / "work"
        workdir.mkdir()
        profile = Profile.from_dict({
            "name": "gemini-test",
            "primary_engine": {"type": "gemini", "binary": "agy", "model": "gemini-3.8-flash"},
            "state_dir": str(tmp_path / "state"),
            "mcp_servers": {"도구": {"command": "도구-서버"}},
        })
        engine = GeminiEngine(profile, RuntimeSettings())
        engine.prepare(_request(workdir=workdir))
        path = workdir / ".agents" / "mcp_config.json"
        before = path.stat().st_mtime_ns

        engine.prepare(_request(workdir=workdir))

        assert path.stat().st_mtime_ns == before


class TestAnswerTruncatedByLimitNotEmittedAsIs:
    """agy reports status=SUCCESS and exit 0 even when --print-timeout cuts the answer.
    Only the stderr text differs; zero duration/usage is an indirect signal and is
    not used.
    """

    TRUNCATED_ERR = (
        "[agy] print timeout after 5s with turn in progress; returning partial output\n"
    )

    def stdout(self, response: str = "1. 첫 줄\n2. 둘째 줄 도중") -> str:
        import json

        return json.dumps({
            "event": "result",
            "result": {
                "conversation_id": "c1", "status": "SUCCESS", "response": response,
                "duration_seconds": 0, "num_turns": 1,
                "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            },
        }, ensure_ascii=False)

    def parse(self, tmp_path, stderr: str):
        return _engine(tmp_path).parse(self.stdout(), stderr, 0)

    def test_notifies_that_it_was_truncated(self, tmp_path) -> None:
        answer = self.parse(tmp_path, self.TRUNCATED_ERR)
        assert TRUNCATION_NOTICE in answer.body

    def test_what_was_received_is_not_thrown_away(self, tmp_path) -> None:
        """A partial answer is still useful. Rerunning from scratch as a fallback hits
        the same limit again."""
        answer = self.parse(tmp_path, self.TRUNCATED_ERR)
        assert answer.ok is True
        assert "1. 첫 줄" in answer.body

    def test_leaves_truncation_in_the_audit(self, tmp_path) -> None:
        answer = self.parse(tmp_path, self.TRUNCATED_ERR)
        assert answer.raw.get("truncated") is True

    def test_it_is_not_attached_to_a_normal_completion(self, tmp_path) -> None:
        answer = self.parse(tmp_path, "")
        assert TRUNCATION_NOTICE not in answer.body
        assert answer.raw.get("truncated") is not True

    def test_other_warnings_are_not_truncation(self, tmp_path) -> None:
        """Treating any stderr output as truncation changes the answer over one warning line."""
        answer = self.parse(tmp_path, "[agy] warning: something else\n")
        assert answer.raw.get("truncated") is not True


class TestAllowlistLoadedAsPhrasing:
    """agy cannot take ALLOWLIST arguments, so the allowlist is written into the prompt
    to keep all engines consistent. This checks the text is actually sent.
    """

    def _prompt(self, tmp_path: Path, tools: ToolSelection) -> str:
        cmd = _engine(tmp_path).build_command(_request(tools=tools))
        return cmd[cmd.index("-p") + 1]

    def test_phrase_is_loaded_into_read_only_request(self, tmp_path: Path) -> None:
        prompt = self._prompt(tmp_path, ToolSelection.allow(["Read", "Grep"]))
        assert "읽기만 한다" in prompt

    def test_mixed_in_writes_carry_the_name(self, tmp_path: Path) -> None:
        prompt = self._prompt(tmp_path, ToolSelection.allow(["Read", "Write"]))
        assert "Write" in prompt

    def test_it_is_not_carried_in_a_request_without_restriction(self, tmp_path: Path) -> None:
        prompt = self._prompt(tmp_path, ToolSelection.unrestricted())
        assert "이번 턴은 읽기만 한다" not in prompt
        assert "쓸 수 있는 것은 다음뿐이다" not in prompt
