"""All three engines detect login expiry the same way.

Detection lives in Engine; each engine supplies only its own phrases. claude
emits 'Please run /login' and 'Failed to authenticate'; agy emits
'authentication required. Run ... to log in.' and 'You are currently not signed in.'
"""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

import pytest
from test_engine import claude_profile, codex_profile, gemini_profile
from test_engine_capability import SETTINGS

from slack_cli_agent.engine.base import EngineResponse
from slack_cli_agent.engine.claude import ClaudeEngine
from slack_cli_agent.engine.codex import CodexEngine
from slack_cli_agent.engine.gemini import GeminiEngine


def 실패(**kw) -> EngineResponse:
    기본: dict[str, object] = {
        "ok": False, "body": "처리에 실패했습니다.", "session_id": None,
        "model_actual": None, "elapsed": 0.0, "turns": None, "usage": None,
        "failure_reason": "nonzero_exit",
    }
    return EngineResponse(**{**기본, **kw})


@pytest.fixture
def 엔진들(tmp_path: Path):
    return {
        "claude": ClaudeEngine(claude_profile(tmp_path), SETTINGS),
        "codex": CodexEngine(codex_profile(tmp_path), SETTINGS),
        "gemini": GeminiEngine(gemini_profile(tmp_path), SETTINGS),
    }


class Test세_엔진이_모두_판정한다:
    #: Output each CLI actually emits when its login lapses.
    실측문구: ClassVar[dict[str, str]] = {
        "claude": "Please run /login · API Error: 401",
        "codex": "ERROR codex_login::auth::manager: Failed to refresh token: "
                 '401 Unauthorized: {"code": "refresh_token_invalidated"}',
        "gemini": "Error: authentication required. Run 'agy login' to log in.",
    }

    def test_자기_엔진의_문구를_인증_실패로_본다(self, 엔진들) -> None:
        for 이름, 엔진 in 엔진들.items():
            사유 = 엔진.detect_auth_failure(실패(raw={"stderr": self.실측문구[이름]}))
            assert 사유 is not None, 이름

    def test_안내에_다시_로그인하는_법이_들어간다(self, 엔진들) -> None:
        for 이름, 엔진 in 엔진들.items():
            사유 = 엔진.detect_auth_failure(실패(raw={"stderr": self.실측문구[이름]}))
            assert "로그인" in (사유 or ""), 이름

    def test_성공한_응답은_인증_실패가_아니다(self, 엔진들) -> None:
        성공 = EngineResponse(
            ok=True, body="Please run /login 이 무슨 뜻인지 물어보셨습니다.", session_id=None,
            model_actual=None, elapsed=0.0, turns=None, usage=None,
        )
        for 이름, 엔진 in 엔진들.items():
            assert 엔진.detect_auth_failure(성공) is None, 이름

    def test_실패_본문에_있는_문구로는_판정하지_않는다(self, 엔진들) -> None:
        # The body can hold user-written text; matching it would switch engines.
        응답 = 실패(body="Please run /login 이 무슨 뜻인지 물어보셨습니다.",
                  raw={"stderr": "timeout after 600s"})
        for 이름, 엔진 in 엔진들.items():
            assert 엔진.detect_auth_failure(응답) is None, 이름

    def test_도구가_낸_인증_오류는_판정하지_않는다(self, 엔진들) -> None:
        도구출력 = [
            "MCP session expired for airflow - send mcp_reconnect and retry",
            "MCP server authentication required for notion",
            "ERROR rmcp::transport::worker: worker quit with fatal: HTTP 401 Unauthorized",
            "fatal: could not read Username for 'https://github.com': not logged in",
            "An error occurred (InvalidApiKey) when calling the GetObject operation",
        ]
        for 이름, 엔진 in 엔진들.items():
            for 줄 in 도구출력:
                assert 엔진.detect_auth_failure(실패(raw={"stderr": 줄})) is None, (이름, 줄)

    def test_MCP_서버의_401은_인증_실패가_아니다(self, 엔진들) -> None:
        for 이름, 엔진 in 엔진들.items():
            응답 = 실패(raw={"stderr": "ERROR rmcp::transport::worker: "
                            "worker quit with fatal: HTTP 401 Unauthorized"})
            assert 엔진.detect_auth_failure(응답) is None, 이름

    def test_다른_엔진의_문구로는_판정하지_않는다(self, 엔진들) -> None:
        for 낸쪽 in 엔진들:
            for 보는쪽, 엔진 in 엔진들.items():
                if 보는쪽 == 낸쪽:
                    continue
                응답 = 실패(raw={"stderr": self.실측문구[낸쪽]})
                assert 엔진.detect_auth_failure(응답) is None, (낸쪽, 보는쪽)


class Test판정이_한_자리에_있다:

    def test_엔진은_판정_함수를_각자_두지_않는다(self, 엔진들) -> None:
        from slack_cli_agent.engine.base import Engine

        for 이름, 엔진 in 엔진들.items():
            assert type(엔진).detect_auth_failure is Engine.detect_auth_failure, 이름

    def test_문구가_없는_엔진은_판정하지_않는다(self, tmp_path: Path) -> None:
        from slack_cli_agent.engine.base import Engine

        class 문구없는엔진(ClaudeEngine):
            AUTH_FAILURE_MARKERS: ClassVar[tuple[str, ...]] = ()

        엔진 = 문구없는엔진(claude_profile(tmp_path), SETTINGS)
        assert Engine.detect_auth_failure(엔진, 실패(raw={"stderr": "Please run /login"})) is None


class Test응답의_어느_자리든_본다:

    @pytest.mark.parametrize("자리", ["stderr", "stdout", "result", "error"])
    def test_자리마다_같게_본다(self, 엔진들, 자리: str) -> None:
        응답 = 실패(failure_reason="is_error", raw={자리: "Please run /login"})
        assert 엔진들["claude"].detect_auth_failure(응답) is not None


class Test클로드_API_상태코드_401:
    """claude also reports login expiry as api_error_status 401 in the result.

    The field is the CLI's own API call result, so it does not mix with an MCP server's 401.
    """

    운영결과: ClassVar[dict[str, object]] = {
        "type": "result", "subtype": "success", "is_error": True,
        "api_error_status": 401, "terminal_reason": "api_error",
        "result": "Failed to authenticate. API Error: 401 OAuth access token has expired. "
                  "Re-authenticate to continue.",
        "session_id": "43d62be6-01cb-4f91-ae13-1305a8c47434",
    }

    def test_운영_만료_결과는_계속_탐지한다(self, 엔진들) -> None:
        import json

        claude = 엔진들["claude"]
        응답 = claude.parse(json.dumps(self.운영결과), "", 1)
        assert claude.detect_auth_failure(응답) is not None
        응답 = claude.parse(json.dumps(self.운영결과), "", 0)
        assert claude.detect_auth_failure(응답) is not None

    def test_문구_없이_401_만_와도_탐지한다(self, 엔진들) -> None:
        import json

        claude = 엔진들["claude"]
        결과 = {**self.운영결과, "result": "API Error: 401 token expired"}
        for 종료코드 in (0, 1):
            응답 = claude.parse(json.dumps(결과), "", 종료코드)
            assert claude.detect_auth_failure(응답) is not None, 종료코드

    def test_401_이_아닌_상태코드는_인증_실패가_아니다(self, 엔진들) -> None:
        import json

        claude = 엔진들["claude"]
        결과 = {**self.운영결과, "api_error_status": 500, "result": "API Error: 500 overloaded"}
        for 종료코드 in (0, 1):
            응답 = claude.parse(json.dumps(결과), "", 종료코드)
            assert claude.detect_auth_failure(응답) is None, 종료코드

    def test_Cloudflare_403은_새_세션_재시도를_막지_않는다(self, 엔진들) -> None:
        """A transient Cloudflare 403 also starts with 'Failed to authenticate.'.

        Misclassifying it as login expiry would block the pipeline's fresh-session retry.
        """
        import json

        claude = 엔진들["claude"]
        결과 = {
            **self.운영결과,
            "api_error_status": 403,
            "result": "Failed to authenticate. API Error: 403 Attention Required! | Cloudflare",
        }
        for 종료코드 in (0, 1):
            응답 = claude.parse(json.dumps(결과), "", 종료코드)
            assert claude.detect_auth_failure(응답) is None, 종료코드

    def test_다른_엔진은_401_필드로_판정하지_않는다(self, 엔진들) -> None:
        for 이름 in ("codex", "gemini"):
            응답 = 실패(raw={"api_error_status": 401, "stderr": "boom"})
            assert 엔진들[이름].detect_auth_failure(응답) is None, 이름

    @pytest.mark.parametrize("문구", [
        "OAuth token has been revoked. Please run /login",
        "API Error: 401 OAuth access token has expired.",
        "OAuth token has been revoked.",
    ])
    def test_OAuth_만료_폐기_문구를_탐지한다(self, 엔진들, 문구: str) -> None:
        응답 = 실패(failure_reason="is_error", raw={"result": 문구})
        assert 엔진들["claude"].detect_auth_failure(응답) is not None


class Test토큰_부재도_전환_계기다:
    """A missing token variable alone is not a failure; keychain login also works.

    With neither, the CLI prints 'Not logged in · Please run /login', which must
    trigger the same switch as login expiry.
    """

    def test_로그인_없음_결과가_인증_실패로_잡힌다(self, 엔진들) -> None:
        import json

        claude = 엔진들["claude"]
        결과 = {"type": "result", "subtype": "success", "is_error": True,
                "result": "Not logged in · Please run /login"}
        for 종료코드 in (0, 1):
            응답 = claude.parse(json.dumps(결과), "", 종료코드)
            assert claude.detect_auth_failure(응답) is not None, 종료코드

    def test_JSON_아닌_로그인_없음_출력도_잡힌다(self, 엔진들) -> None:
        claude = 엔진들["claude"]
        응답 = claude.parse("Not logged in · Please run /login\n", "", 1)
        assert claude.detect_auth_failure(응답) is not None
