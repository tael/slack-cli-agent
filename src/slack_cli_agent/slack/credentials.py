"""Where the two Slack tokens come from.

Slack needs two separate credentials: a bot token for workspace API calls and
an app token for the Socket Mode connection. Each is resolved on its own, so a
deployment can pass one as an argument and keep the other in a file.

The file is only opened when it is actually the chosen source, which keeps a
deployment that already sets the environment variables from being blocked by a
credentials file it does not use.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..core.errors import ConfigError
from ..core.secrets import redact
from . import keychain_backend as kb
from .web_client import web_client

if TYPE_CHECKING:
    from ..config.profile import Profile

log = logging.getLogger(__name__)

BOT_TOKEN_ENV = "SLACK_BOT_TOKEN"
APP_TOKEN_ENV = "SLACK_APP_TOKEN"
# Fallback used only to read channels the bot token cannot see (uninvited public channels).
USER_TOKEN_ENV = "SLACK_USER_TOKEN"
# A browser session token (xoxc) only works together with the d cookie (xoxd).
# Leave empty for an xoxp token.
USER_COOKIE_ENV = "SLACK_USER_COOKIE"
# Read from the macOS keychain when the credentials file and environment are empty.
# An empty value skips the keychain.
USER_KEYCHAIN_ENV = "SLACK_USER_KEYCHAIN_SERVICE"
#: One keychain service holds both values, keyed by account name.
KEYCHAIN_ACCOUNTS = {"user_token": "xoxc", "user_cookie": "xoxd"}

_ALLOWED_KEYS = frozenset({"bot_token", "app_token", "user_token", "user_cookie"})
# Anything readable by group or other. An 0400 file is stricter than 0600 and
# is accepted; requiring exactly 0600 would reject it.
_SHARED_BITS = stat.S_IRWXG | stat.S_IRWXO
# A credentials file is two short tokens; anything larger is not one.
_MAX_FILE_BYTES = 64 * 1024


@dataclass(frozen=True)
class SlackCredentials:
    bot_token: str = ""
    app_token: str = ""
    user_token: str = ""
    user_cookie: str = ""


def read_keychain_item(service: str, account: str) -> str:
    """Value of one keychain item, or empty if absent or no backend exists.

    The value is returned only, never logged. Failure is judged by exit code alone.
    """
    kind = kb.backend_kind()
    if kind is None:
        return ""
    if kind != "security":
        try:
            return kb.linux_lookup(service, account).strip()
        except RuntimeError:
            return ""
    try:
        done = subprocess.run(
            [kb.SECURITY_BIN, "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if done.returncode != 0:
        return ""
    return done.stdout.strip()


class CredentialResolver:
    """Resolves each token from arguments, the environment, then the file.

    The file is read at most once. Reading it per token would let the two
    tokens come from different versions of the same file.
    """

    def __init__(
        self,
        *,
        default_path: Path,
        configured_path: Path | None,
        env: Mapping[str, str] | None = None,
        keychain_reader: Callable[[str, str], str] | None = None,
    ) -> None:
        if configured_path is not None and not configured_path.is_absolute():
            raise ConfigError(
                f"credentials_file 은 절대경로여야 한다 : {redact(str(configured_path))}"
            )
        self._default_path = default_path
        self._configured_path = configured_path
        self._env = os.environ if env is None else env
        self._loaded: SlackCredentials | None = None
        self._keychain_reader = keychain_reader or read_keychain_item

    def bot_token(self, given: str | None = None) -> str:
        return self._resolve(given, BOT_TOKEN_ENV, "bot_token")

    def app_token(self, given: str | None = None) -> str:
        return self._resolve(given, APP_TOKEN_ENV, "app_token")

    def user_token(self, given: str | None = None) -> str:
        """Owner personal session token. Empty when unset, which itself turns the fallback off."""
        return self._resolve(given, USER_TOKEN_ENV, "user_token")

    def user_cookie(self, given: str | None = None) -> str:
        return self._resolve(given, USER_COOKIE_ENV, "user_cookie")

    def _resolve(self, given: str | None, env_name: str, field: str) -> str:
        if given:
            return given
        from_env = self._env.get(env_name, "")
        if from_env:
            return from_env
        from_file = str(getattr(self._load(), field))
        if from_file:
            return from_file
        return self._from_keychain(field)

    def _from_keychain(self, field: str) -> str:
        """Read the owner session values from the keychain when the credentials file and environment are empty.

        Bot and app tokens are out of scope: they live in the credentials file, and a
        missing one fails startup so the omission shows at once.
        """
        account = KEYCHAIN_ACCOUNTS.get(field, "")
        service = self._env.get(USER_KEYCHAIN_ENV, "")
        if not account or not service:
            return ""
        try:
            return self._keychain_reader(service, account)
        except Exception:  # noqa: BLE001
            log.warning("키체인에서 소유자 세션 값을 읽지 못했다 (계정 %s)", account)
            return ""

    def _load(self) -> SlackCredentials:
        if self._loaded is None:
            self._loaded = self._read_file()
        return self._loaded

    def _read_file(self) -> SlackCredentials:
        raw_path = self._configured_path or self._default_path
        # The path itself can carry a token — someone names the file after it.
        # Every message below prints this, not the real path.
        path = redact(str(raw_path))
        try:
            # O_NOFOLLOW plus fstat on the open descriptor: checking the path
            # and then opening it again would let the file be swapped for a
            # symlink in between. O_NONBLOCK because opening a FIFO read-only
            # blocks until a writer appears, which would hang startup with no
            # log line — the regular-file check runs after the open.
            fd = os.open(raw_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            if self._configured_path is not None:
                raise ConfigError(f"프로필이 가리킨 자격 파일이 없다 : {path}") from None
            # Nothing configured anywhere is a normal fresh install; whoever
            # needs the token reports that it is missing.
            return SlackCredentials()
        except OSError as exc:
            raise ConfigError(f"자격 파일을 열지 못했다 : {path} ({type(exc).__name__})") from exc
        try:
            self._check_descriptor(fd, path)
            return self._parse(os.read(fd, _MAX_FILE_BYTES + 1), path)
        finally:
            os.close(fd)

    @staticmethod
    def _check_descriptor(fd: int, path: str) -> None:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError(f"자격 파일이 일반 파일이 아니다 : {path}")
        if info.st_uid != os.getuid():
            raise ConfigError(f"자격 파일의 소유자가 현재 사용자가 아니다 : {path}")
        if info.st_mode & _SHARED_BITS:
            raise ConfigError(
                f"자격 파일을 소유자 말고도 읽을 수 있다. 권한을 600 으로 바꿔라 : {path}"
            )
        if info.st_size > _MAX_FILE_BYTES:
            raise ConfigError(f"자격 파일이 너무 크다 : {path}")

    @staticmethod
    def _parse(payload: bytes, path: str) -> SlackCredentials:
        # Nothing read out of this file reaches an error message, key names
        # included: a token pasted as a key would otherwise print.
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConfigError(f"자격 파일을 읽지 못했다 : {path} ({type(exc).__name__})") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"자격 파일의 최상위가 객체가 아니다 : {path}")
        unknown = len(set(data) - _ALLOWED_KEYS)
        if unknown:
            raise ConfigError(
                f"자격 파일에 모르는 키가 {unknown}개 있다. "
                f"bot_token, app_token, user_token, user_cookie 만 쓴다 : {path}"
            )
        for key in sorted(data):
            value = data[key]
            if not isinstance(value, str) or not value:
                raise ConfigError(f"자격 파일의 {key} 가 비어 있지 않은 문자열이 아니다 : {path}")
        return SlackCredentials(
            bot_token=str(data.get("bot_token", "")),
            app_token=str(data.get("app_token", "")),
            user_token=str(data.get("user_token", "")),
            user_cookie=str(data.get("user_cookie", "")),
        )


def owner_session_client(resolver: CredentialResolver, *, owner_user_id: str = "") -> object | None:
    """Client that reads Slack as the owner user session. None when user_token is unset,
    in which case the owner turn's link prefetch also uses the bot token only.

    Callers use it on owner turns only. This client reads even private conversations
    the owner is a member of.

    Logs a warning when owner_user_id is set but no session could be built.
    """
    token = resolver.user_token()
    if not token:
        if owner_user_id:
            log.warning(
                "소유자 세션 토큰이 없다. 자격 파일 user_token 또는 %s 가 비어 있어 "
                "봇이 초대되지 않은 비공개 링크는 소유자 턴에도 읽지 않는다",
                USER_TOKEN_ENV,
            )
        return None
    cookie = resolver.user_cookie()
    if token.startswith("xoxc-") and not cookie:
        # A browser session token fails with invalid_auth without the d cookie.
        log.warning(
            "소유자 세션 토큰이 xoxc 인데 user_cookie(%s) 가 없어 소유자 세션을 끈다",
            USER_COOKIE_ENV,
        )
        return None
    headers = {"Cookie": "d=" + cookie} if cookie else {}
    client: object = web_client(token, headers=headers)
    return client


def resolver_for(profile: Profile, env: Mapping[str, str] | None = None) -> CredentialResolver:
    """One construction site, so every entry point resolves tokens the same way."""
    return CredentialResolver(
        default_path=profile.paths.credentials,
        configured_path=profile.credentials_file,
        env=env,
    )
