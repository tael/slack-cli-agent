"""Checks for the engine's credential isolation options."""

from __future__ import annotations

import os
import sys
from typing import ClassVar

from ..config.settings import RuntimeSettings
from ..core.errors import ConfigError
from ..engine.isolation import configured_token_file, read_token_file, run_as_problem
from .check import CheckResult, PreflightCheck, PreflightContext


def _settings_of(ctx: PreflightContext) -> RuntimeSettings:
    return RuntimeSettings().override(ctx.profile.settings_override)


class EngineIdentityCheck(PreflightCheck):
    """Judges which user the engine child will run as.

    With `engine_run_as` set, a host that cannot honor it fails boot: every
    turn would otherwise fail at spawn. With it unset, a root bot on Linux
    whose credentials file exists is warned, because the engine runs as the
    same user and can open that file (the read guard covers claude only).
    """

    name: ClassVar[str] = "engine_identity"

    def run(self, ctx: PreflightContext) -> CheckResult:
        user = _settings_of(ctx).engine_run_as.strip()
        if user:
            problem = run_as_problem(user)
            if problem:
                return CheckResult(ok=False, detail=f"settings.engine_run_as={user} : {problem}")
            return CheckResult(ok=True, detail=f"엔진을 {user} 사용자로 실행한다")
        credentials = ctx.profile.paths.credentials
        if sys.platform.startswith("linux") and os.geteuid() == 0 and credentials.is_file():
            return CheckResult(
                ok=False,
                detail=(
                    f"엔진이 root 로 실행되어 자격 파일을 읽을 수 있다 : {credentials} - "
                    "settings.engine_run_as 로 비특권 사용자를 지정한다"
                ),
                fatal=False,
            )
        return CheckResult(ok=True, detail="엔진 실행 사용자 점검 통과")


class OauthTokenFileCheck(PreflightCheck):
    """Reads the configured Claude token file once, so a bad path or mode stops boot, not each turn."""

    name: ClassVar[str] = "oauth_token_file"

    def run(self, ctx: PreflightContext) -> CheckResult:
        path = configured_token_file(_settings_of(ctx).claude_oauth_token_file, os.environ)
        if not path:
            return CheckResult(ok=True, detail="OAuth 토큰 파일을 쓰지 않는다")
        try:
            read_token_file(path)
        except ConfigError as exc:
            return CheckResult(ok=False, detail=str(exc))
        return CheckResult(ok=True, detail="OAuth 토큰 파일 점검 통과")
