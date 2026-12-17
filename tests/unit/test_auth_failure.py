"""All three engines detect login expiry the same way.

Detection lives in Engine; each engine supplies only its own phrases. claude
emits 'Please run /login' and 'Failed to authenticate'; agy emits
'authentication required. Run ... to log in.' and 'You are currently not signed in.'
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import ClassVar

import pytest
from test_engine import claude_profile, codex_profile, gemini_profile
from test_engine_capability import SETTINGS

from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine


def failure(**kw) -> EngineResponse:
    default: dict[str, object] = {
        "ok": False, "body": "처리에 실패했습니다.", "session_id": None,
        "model_actual": None, "elapsed": 0.0, "turns": None, "usage": None,
        "failure_reason": "nonzero_exit",
    }
    return EngineResponse(**{**default, **kw})


@pytest.fixture
def engines(tmp_path: Path):
    return {
        "claude": ClaudeEngine(claude_profile(tmp_path), SETTINGS),
        "codex": CodexEngine(codex_profile(tmp_path), SETTINGS),
        "gemini": GeminiEngine(gemini_profile(tmp_path), SETTINGS),
    }


class TestAllThreeEnginesJudge:
    #: Output each CLI actually emits when its login lapses.
    measured_phrase: ClassVar[dict[str, str]] = {
        "claude": "Please run /login · API Error: 401",
        "codex": "ERROR codex_login::auth::manager: Failed to refresh token: "
                 '401 Unauthorized: {"code": "refresh_token_invalidated"}',
        "gemini": "Error: authentication required. Run 'agy login' to log in.",
    }

    def test_sees_own_engine_phrase_as_auth_failure(self, engines) -> None:
        for name, engine in engines.items():
            reason = engine.detect_auth_failure(failure(raw={"stderr": self.measured_phrase[name]}))
            assert reason is not None, name

    def test_guidance_includes_how_to_log_in_again(self, engines) -> None:
        for name, engine in engines.items():
            reason = engine.detect_auth_failure(failure(raw={"stderr": self.measured_phrase[name]}))
            assert "로그인" in (reason or ""), name

    def test_successful_response_is_not_auth_failure(self, engines) -> None:
        success = EngineResponse(
            ok=True, body="Please run /login 이 무슨 뜻인지 물어보셨습니다.", session_id=None,
            model_actual=None, elapsed=0.0, turns=None, usage=None,
        )
        for name, engine in engines.items():
            assert engine.detect_auth_failure(success) is None, name

    def test_no_verdict_from_phrase_in_failure_body(self, engines) -> None:
        # The body can hold user-written text; matching it would switch engines.
        response = failure(body="Please run /login 이 무슨 뜻인지 물어보셨습니다.",
                  raw={"stderr": "timeout after 600s"})
        for name, engine in engines.items():
            assert engine.detect_auth_failure(response) is None, name

    def test_does_not_judge_an_auth_error_emitted_by_a_tool(self, engines) -> None:
        tool_output = [
            "MCP session expired for airflow - send mcp_reconnect and retry",
            "MCP server authentication required for notion",
            "ERROR rmcp::transport::worker: worker quit with fatal: HTTP 401 Unauthorized",
            "fatal: could not read Username for 'https://github.com': not logged in",
            "An error occurred (InvalidApiKey) when calling the GetObject operation",
        ]
        for name, engine in engines.items():
            for line_text in tool_output:
                assert engine.detect_auth_failure(failure(raw={"stderr": line_text})) is None, (name, line_text)

    def test_mcp_server_401_is_not_auth_failure(self, engines) -> None:
        for name, engine in engines.items():
            response = failure(raw={"stderr": "ERROR rmcp::transport::worker: "
                            "worker quit with fatal: HTTP 401 Unauthorized"})
            assert engine.detect_auth_failure(response) is None, name

    def test_does_not_judge_by_another_engines_phrase(self, engines) -> None:
        for emitting_side in engines:
            for viewing_side, engine in engines.items():
                if viewing_side == emitting_side:
                    continue
                response = failure(raw={"stderr": self.measured_phrase[emitting_side]})
                assert engine.detect_auth_failure(response) is None, (emitting_side, viewing_side)


class TestVerdictLivesInOnePlace:

    def test_engines_do_not_each_keep_a_verdict_function(self, engines) -> None:
        from slack_cli_agent.engine.base import Engine

        for name, engine in engines.items():
            assert type(engine).detect_auth_failure is Engine.detect_auth_failure, name

    def test_an_engine_without_a_phrase_makes_no_verdict(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.base import Engine

        class phraseless_engine(ClaudeEngine):
            AUTH_FAILURE_MARKERS: ClassVar[tuple[str, ...]] = ()

        engine = phraseless_engine(claude_profile(tmp_path), SETTINGS)
        assert Engine.detect_auth_failure(engine, failure(raw={"stderr": "Please run /login"})) is None


class TestChecksAnyPositionInResponse:

    @pytest.mark.parametrize("slot", ["stderr", "stdout", "result", "error"])
    def test_sees_every_slot_the_same(self, engines, slot: str) -> None:
        response = failure(failure_reason="is_error", raw={slot: "Please run /login"})
        assert engines["claude"].detect_auth_failure(response) is not None


class TestClaudeApiStatusCode401:
    """claude also reports login expiry as api_error_status 401 in the result.

    The field is the CLI's own API call result, so it does not mix with an MCP server's 401.
    """

    production_result: ClassVar[dict[str, object]] = {
        "type": "result", "subtype": "success", "is_error": True,
        "api_error_status": 401, "terminal_reason": "api_error",
        "result": "Failed to authenticate. API Error: 401 OAuth access token has expired. "
                  "Re-authenticate to continue.",
        "session_id": "43d62be6-01cb-4f91-ae13-1305a8c47434",
    }

    def test_continues_detecting_ops_expiry_result(self, engines) -> None:
        import json

        claude = engines["claude"]
        response = claude.parse(json.dumps(self.production_result), "", 1)
        assert claude.detect_auth_failure(response) is not None
        response = claude.parse(json.dumps(self.production_result), "", 0)
        assert claude.detect_auth_failure(response) is not None

    def test_even_with_only_a_401_and_no_phrase_it_detects(self, engines) -> None:
        import json

        claude = engines["claude"]
        result = {**self.production_result, "result": "API Error: 401 token expired"}
        for exit_code in (0, 1):
            response = claude.parse(json.dumps(result), "", exit_code)
            assert claude.detect_auth_failure(response) is not None, exit_code

    def test_status_code_other_than_401_is_not_auth_failure(self, engines) -> None:
        import json

        claude = engines["claude"]
        result = {**self.production_result, "api_error_status": 500, "result": "API Error: 500 overloaded"}
        for exit_code in (0, 1):
            response = claude.parse(json.dumps(result), "", exit_code)
            assert claude.detect_auth_failure(response) is None, exit_code

    def test_cloudflare_403_does_not_block_new_session_retry(self, engines) -> None:
        """A transient Cloudflare 403 also starts with 'Failed to authenticate.'.

        Misclassifying it as login expiry would block the pipeline's fresh-session retry.
        """
        import json

        claude = engines["claude"]
        result = {
            **self.production_result,
            "api_error_status": 403,
            "result": "Failed to authenticate. API Error: 403 Attention Required! | Cloudflare",
        }
        for exit_code in (0, 1):
            response = claude.parse(json.dumps(result), "", exit_code)
            assert claude.detect_auth_failure(response) is None, exit_code

    def test_other_engines_do_not_judge_by_the_401_field(self, engines) -> None:
        for name in ("codex", "gemini"):
            response = failure(raw={"api_error_status": 401, "stderr": "boom"})
            assert engines[name].detect_auth_failure(response) is None, name

    @pytest.mark.parametrize("phrase", [
        "OAuth token has been revoked. Please run /login",
        "API Error: 401 OAuth access token has expired.",
        "OAuth token has been revoked.",
    ])
    def test_detects_oauth_expiry_revocation_phrase(self, engines, phrase: str) -> None:
        response = failure(failure_reason="is_error", raw={"result": phrase})
        assert engines["claude"].detect_auth_failure(response) is not None


class TestMissingTokenIsAlsoSwitchTrigger:
    """A missing token variable alone is not a failure; keychain login also works.

    With neither, the CLI prints 'Not logged in · Please run /login', which must
    trigger the same switch as login expiry.
    """

    def test_a_not_logged_in_result_is_caught_as_an_auth_failure(self, engines) -> None:
        import json

        claude = engines["claude"]
        result = {"type": "result", "subtype": "success", "is_error": True,
                "result": "Not logged in · Please run /login"}
        for exit_code in (0, 1):
            response = claude.parse(json.dumps(result), "", exit_code)
            assert claude.detect_auth_failure(response) is not None, exit_code

    def test_non_json_not_logged_in_output_also_caught(self, engines) -> None:
        claude = engines["claude"]
        response = claude.parse("Not logged in · Please run /login\n", "", 1)
        assert claude.detect_auth_failure(response) is not None


class TestCodexReadsOnlyItsOwnErrors:
    """A killed codex turn carries tool output in stdout; only CLI errors count."""

    marker = '{"code": "refresh_token_invalidated"}'

    def _tool_output_stdout(self) -> str:
        item = {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "command": "sed -n 2490,2500p tests/unit/test_engine.py",
                "aggregated_output": (
                    "2497 |  stderr=\"ERROR codex_login::auth::manager: Failed to refresh token: \"\n"
                    f"2498 |  '401 Unauthorized: {self.marker}',\n"
                ),
                "exit_code": 0,
                "status": "completed",
            },
        }
        return json.dumps({"type": "thread.started", "thread_id": "t1"}) + "\n" + json.dumps(item) + "\n"

    def test_marker_in_tool_output_is_not_auth_failure(self, engines) -> None:
        response = failure(raw={"stdout": self._tool_output_stdout(),
                                "stderr": "terminated", "returncode": 1})
        assert engines["codex"].detect_auth_failure(response) is None

    def test_marker_in_error_event_is_detected(self, engines) -> None:
        stdout = json.dumps({"type": "error", "message": f"401 Unauthorized: {self.marker}"})
        response = failure(raw={"stdout": stdout, "stderr": "", "returncode": 1})
        assert engines["codex"].detect_auth_failure(response) is not None

    def test_marker_in_turn_failed_message_is_detected(self, engines) -> None:
        stdout = json.dumps({"type": "turn.failed",
                             "error": {"message": f"401 Unauthorized: {self.marker}"}})
        response = failure(raw={"stdout": stdout, "stderr": "", "returncode": 1})
        assert engines["codex"].detect_auth_failure(response) is not None
