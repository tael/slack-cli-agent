"""Slack token sources: env vars and the credentials file.

Precedence is applied per token: explicit argument, env var, credentials file.
Putting the file before env vars would ignore a changed env var while a stale
file remains.

The credentials file is checked only when actually chosen. A violation is
rejected; starting with a warning would accept a state that leaks secrets.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import threading
from pathlib import Path

import pytest
from preflight_support import 통과하는_suite

from slack_cli_agent.cli import IngressCommand, InitCommand, SlackCliAgent
from slack_cli_agent.config.profile import Profile, validate_profile_name
from slack_cli_agent.core.application import Application
from slack_cli_agent.core.errors import ConfigError
from slack_cli_agent.core.secrets import contains_secret, redact
from slack_cli_agent.slack.credentials import (
    APP_TOKEN_ENV,
    BOT_TOKEN_ENV,
    USER_KEYCHAIN_ENV,
    CredentialResolver,
    SlackCredentials,
    read_keychain_item,
    resolver_for,
)
from slack_cli_agent.web.editor import ProfileEditor


def _자격파일(path: Path, **tokens: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(tokens), encoding="utf-8")
    path.chmod(0o600)
    return path


def _해석기(
    tmp_path: Path, env: dict[str, str] | None = None, file: Path | None = None
) -> CredentialResolver:
    return CredentialResolver(
        default_path=file or tmp_path / "credentials.json",
        configured_path=None,
        env=env or {},
    )


class Test키체인폴백:
    """Owner session tokens originate in the keychain; fall back to it when the
    credentials file lacks them, or the owner session stays off.
    """

    def _키체인(self, tmp_path: Path, service: str = "shinji/tael-slack") -> CredentialResolver:
        읽은값 = {("shinji/tael-slack", "xoxc"): "xoxc-키체인", ("shinji/tael-slack", "xoxd"): "xoxd-키체인"}
        return CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=None,
            env={USER_KEYCHAIN_ENV: service} if service else {},
            keychain_reader=lambda s, a: 읽은값.get((s, a), ""),
        )

    def test_자격_파일에_없으면_키체인에서_읽는다(self, tmp_path: Path) -> None:
        해석기 = self._키체인(tmp_path)
        assert 해석기.user_token() == "xoxc-키체인"
        assert 해석기.user_cookie() == "xoxd-키체인"

    def test_자격_파일_값이_키체인보다_앞이다(self, tmp_path: Path) -> None:
        _자격파일(tmp_path / "credentials.json", user_token="파일값")
        해석기 = CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=None,
            env={USER_KEYCHAIN_ENV: "shinji/tael-slack"},
            keychain_reader=lambda s, a: "키체인값",
        )
        assert 해석기.user_token() == "파일값"

    def test_서비스명이_없으면_키체인을_보지_않는다(self, tmp_path: Path) -> None:
        불림 = []
        해석기 = CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=None,
            env={},
            keychain_reader=lambda s, a: 불림.append((s, a)) or "키체인값",
        )
        assert 해석기.user_token() == ""
        assert 불림 == []

    def test_봇_토큰은_키체인에서_읽지_않는다(self, tmp_path: Path) -> None:
        해석기 = CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=None,
            env={USER_KEYCHAIN_ENV: "shinji/tael-slack"},
            keychain_reader=lambda s, a: "키체인값",
        )
        assert 해석기.bot_token() == ""
        assert 해석기.app_token() == ""

    def test_키체인_읽기가_터져도_빈_값으로_넘어간다(self, tmp_path: Path) -> None:
        def 터진다(service: str, account: str) -> str:
            raise RuntimeError("키체인 잠김")

        해석기 = CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=None,
            env={USER_KEYCHAIN_ENV: "shinji/tael-slack"},
            keychain_reader=터진다,
        )
        assert 해석기.user_token() == ""

    def test_없는_항목은_빈_문자열이다(self) -> None:
        assert read_keychain_item("shinji/없는서비스-테스트", "없는계정") == ""


class Test우선순위:
    def test_명시_인자가_가장_앞이다(self, tmp_path: Path) -> None:
        _자격파일(tmp_path / "credentials.json", bot_token="파일값")
        해석기 = _해석기(tmp_path, env={BOT_TOKEN_ENV: "환경값"})
        assert 해석기.bot_token(given="인자값") == "인자값"

    def test_환경변수가_자격_파일보다_앞이다(self, tmp_path: Path) -> None:
        _자격파일(tmp_path / "credentials.json", bot_token="파일값")
        assert _해석기(tmp_path, env={BOT_TOKEN_ENV: "환경값"}).bot_token() == "환경값"

    def test_둘_다_없으면_자격_파일에서_읽는다(self, tmp_path: Path) -> None:
        _자격파일(tmp_path / "credentials.json", bot_token="파일값")
        assert _해석기(tmp_path).bot_token() == "파일값"

    def test_아무_데도_없으면_빈_값이다(self, tmp_path: Path) -> None:
        assert _해석기(tmp_path).bot_token() == ""

    def test_토큰마다_따로_고른다(self, tmp_path: Path) -> None:
        """The combination must work: app token passed as an argument, bot token read from the file."""
        _자격파일(tmp_path / "credentials.json", bot_token="파일봇")
        해석기 = _해석기(tmp_path)
        assert 해석기.app_token(given="인자앱") == "인자앱"
        assert 해석기.bot_token() == "파일봇"

    def test_빈_인자는_안_고른_것으로_본다(self, tmp_path: Path) -> None:
        _자격파일(tmp_path / "credentials.json", bot_token="파일값")
        assert _해석기(tmp_path).bot_token(given="") == "파일값"

    def test_앱_토큰도_같은_순서다(self, tmp_path: Path) -> None:
        _자격파일(tmp_path / "credentials.json", app_token="파일값")
        assert _해석기(tmp_path, env={APP_TOKEN_ENV: "환경값"}).app_token() == "환경값"


class Test자격_파일_형식:
    def test_모르는_키는_거부한다(self, tmp_path: Path) -> None:
        _자격파일(tmp_path / "credentials.json", bot_token="값", 웹훅="다른 것")
        with pytest.raises(ConfigError):
            _해석기(tmp_path).bot_token()

    def test_문자열이_아니면_거부한다(self, tmp_path: Path) -> None:
        path = tmp_path / "credentials.json"
        path.write_text(json.dumps({"bot_token": 1234}), encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(ConfigError):
            _해석기(tmp_path).bot_token()

    def test_최상위가_객체가_아니면_거부한다(self, tmp_path: Path) -> None:
        path = tmp_path / "credentials.json"
        path.write_text(json.dumps(["값"]), encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(ConfigError):
            _해석기(tmp_path).bot_token()

    def test_JSON_이_깨졌으면_거부한다(self, tmp_path: Path) -> None:
        path = tmp_path / "credentials.json"
        path.write_text("{이건 JSON 이 아니다", encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(ConfigError):
            _해석기(tmp_path).bot_token()

    def test_오류에_토큰도_본문도_안_담는다(self, tmp_path: Path) -> None:
        path = tmp_path / "credentials.json"
        path.write_text(json.dumps({"bot_token": "xoxb-비밀", "웹훅": "값"}), encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(ConfigError) as 잡힌것:
            _해석기(tmp_path).bot_token()
        assert "xoxb-비밀" not in str(잡힌것.value)
        assert str(path) in str(잡힌것.value)

    def test_모르는_키_이름을_오류에_안_담는다(self, tmp_path: Path) -> None:
        """If a token is pasted into the key slot, printing the key name would send it to the console.
        """
        path = tmp_path / "credentials.json"
        path.write_text(json.dumps({"xoxb-비밀이-키에": "값"}), encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(ConfigError) as 잡힌것:
            _해석기(tmp_path).bot_token()
        assert "xoxb-비밀이-키에" not in str(잡힌것.value)
        assert "1개" in str(잡힌것.value)

    def test_이름있는_파이프는_기동을_멈추지_않고_거부한다(self, tmp_path: Path) -> None:
        """A read-only open blocks until a writer appears. A hang stops startup without a
        single log line, so it opens with O_NONBLOCK.
        """
        path = tmp_path / "credentials.json"
        os.mkfifo(path, 0o600)
        결과: list[object] = []

        def 읽기() -> None:
            try:
                _해석기(tmp_path).bot_token()
            except BaseException as exc:  # noqa: BLE001
                결과.append(exc)

        # A separate thread so a hang is judged as a failure. Called on the same thread, the
        # test itself never ends and CI dies on timeout.
        스레드 = threading.Thread(target=읽기, daemon=True)
        스레드.start()
        스레드.join(timeout=5.0)
        assert not 스레드.is_alive(), "자격 파일 읽기가 멈췄다"
        assert 결과 and isinstance(결과[0], ConfigError)
        assert "일반 파일이 아니다" in str(결과[0])

    def test_너무_큰_파일은_거부한다(self, tmp_path: Path) -> None:
        path = tmp_path / "credentials.json"
        path.write_text(json.dumps({"bot_token": "가" * 100_000}), encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(ConfigError) as 잡힌것:
            _해석기(tmp_path).bot_token()
        # Distinguish this from failing while parsing truncated content, which would leave a wrong reason.
        assert "너무 크다" in str(잡힌것.value)

    def test_한쪽_토큰만_있어도_된다(self, tmp_path: Path) -> None:
        _자격파일(tmp_path / "credentials.json", bot_token="값")
        해석기 = _해석기(tmp_path)
        assert 해석기.bot_token() == "값"
        assert 해석기.app_token() == ""


class Test파일_권한:
    def test_다른_사람이_읽을_수_있으면_거부한다(self, tmp_path: Path) -> None:
        path = _자격파일(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o644)
        with pytest.raises(ConfigError):
            _해석기(tmp_path).bot_token()

    def test_다른_사용자_비트만_켜져도_거부한다(self, tmp_path: Path) -> None:
        """0644 also has the group bit set, so it alone cannot tell whether the other-user bit
        is checked.
        """
        path = _자격파일(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o604)
        with pytest.raises(ConfigError):
            _해석기(tmp_path).bot_token()

    def test_그룹_비트만_켜져도_거부한다(self, tmp_path: Path) -> None:
        path = _자격파일(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o640)
        with pytest.raises(ConfigError):
            _해석기(tmp_path).bot_token()

    def test_실행_비트만_켜져도_거부한다(self, tmp_path: Path) -> None:
        path = _자격파일(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o601)
        with pytest.raises(ConfigError):
            _해석기(tmp_path).bot_token()

    def test_그룹이_읽을_수_있으면_거부한다(self, tmp_path: Path) -> None:
        path = _자격파일(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o640)
        with pytest.raises(ConfigError):
            _해석기(tmp_path).bot_token()

    def test_읽기_전용_0400_은_받는다(self, tmp_path: Path) -> None:
        """Requiring exactly 0600 would reject stricter settings."""
        path = _자격파일(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o400)
        assert _해석기(tmp_path).bot_token() == "값"

    def test_심볼릭_링크는_거부한다(self, tmp_path: Path) -> None:
        진짜 = _자격파일(tmp_path / "진짜.json", bot_token="값")
        링크 = tmp_path / "credentials.json"
        링크.symlink_to(진짜)
        with pytest.raises(ConfigError):
            _해석기(tmp_path).bot_token()

    def test_디렉터리는_거부한다(self, tmp_path: Path) -> None:
        (tmp_path / "credentials.json").mkdir()
        with pytest.raises(ConfigError):
            _해석기(tmp_path).bot_token()

    def test_환경변수가_있으면_파일을_아예_안_본다(self, tmp_path: Path) -> None:
        """Existing operation must not fail to start because of the credentials file."""
        path = _자격파일(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o666)
        assert _해석기(tmp_path, env={BOT_TOKEN_ENV: "환경값"}).bot_token() == "환경값"


class Test파일_부재:
    def test_기본_자리에_없으면_빈_값이다(self, tmp_path: Path) -> None:
        """Right after install there is no credentials file; that is not a config error."""
        assert _해석기(tmp_path).bot_token() == ""

    def test_프로필이_가리킨_파일이_없으면_오류다(self, tmp_path: Path) -> None:
        """If the operator wrote a path and the file is missing, it is a config error."""
        해석기 = CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=tmp_path / "없는파일.json",
            env={},
        )
        with pytest.raises(ConfigError):
            해석기.bot_token()

    def test_프로필이_가리킨_파일을_기본보다_먼저_본다(self, tmp_path: Path) -> None:
        _자격파일(tmp_path / "credentials.json", bot_token="기본값")
        _자격파일(tmp_path / "따로.json", bot_token="지정값")
        해석기 = CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=tmp_path / "따로.json",
            env={},
        )
        assert 해석기.bot_token() == "지정값"

    def test_상대경로를_가리키면_오류다(self, tmp_path: Path) -> None:
        """Profile does not hold the original file path, so a baseline cannot be set."""
        with pytest.raises(ConfigError):
            CredentialResolver(
                default_path=tmp_path / "credentials.json",
                configured_path=Path("상대/경로.json"),
                env={},
            )


class Test파일을_한_번만_읽는다:
    def test_두_토큰을_읽어도_파일은_한_번만_연다(self, tmp_path: Path) -> None:
        """Reading twice makes the bot token and app token disagree if the file changes between reads."""
        path = _자격파일(tmp_path / "credentials.json", bot_token="봇", app_token="앱")
        해석기 = _해석기(tmp_path)
        assert 해석기.bot_token() == "봇"
        os.remove(path)
        assert 해석기.app_token() == "앱"


class TestSlackCredentials값:
    def test_없는_토큰은_빈_문자열이다(self) -> None:
        assert SlackCredentials().bot_token == ""
        assert SlackCredentials().app_token == ""


class Test토큰_형태_탐지:
    def test_워크플로_토큰도_거부한다(self) -> None:
        """xwfp is an official Slack token prefix that the regex lacked."""
        with pytest.raises(ConfigError):
            Profile.from_dict(
                {
                    "name": "봇",
                    "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
                    "owner_dm": "xwfp-비밀값",
                }
            )

    def test_알려진_접두사를_모두_본다(self) -> None:
        for 접두사 in (
            "xoxb",
            "xoxp",
            "xoxa",
            "xoxr",
            "xoxs",
            "xoxe",
            "xoxc",
            "xoxd",
            "xapp",
            "xwfp",
        ):
            assert contains_secret(f"{접두사}-비밀값"), 접두사

    def test_비슷한_문자열은_안_건드린다(self) -> None:
        assert not contains_secret("xoxb")
        assert not contains_secret("보통 문장이다")
        assert redact("보통 경로/파일.json") == "보통 경로/파일.json"


class Testinit_명령:
    """state_dir goes into the profile JSON as is. Not blocking it before writing bypasses
    the profile value check.
    """

    def _실행(self, tmp_path: Path, **인자: str) -> tuple[int, str]:
        parser = argparse.ArgumentParser()
        command = InitCommand()
        command.add_arguments(parser)
        원시 = [
            "--name",
            인자.get("name", "봇"),
            "--profile-dir",
            인자.get("profile_dir", str(tmp_path)),
        ]
        if "state_dir" in 인자:
            원시 += ["--state-dir", 인자["state_dir"]]
        출력 = io.StringIO()
        return command.execute(parser.parse_args(원시), 출력), 출력.getvalue()

    def test_토큰이_박힌_상태_디렉터리를_거부한다(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError) as 잡힌것:
            self._실행(tmp_path, state_dir=str(tmp_path / "xoxb-비밀값"))
        assert "xoxb-비밀값" not in str(잡힌것.value)
        assert not list(tmp_path.glob("*.json"))

    def test_토큰이_박힌_이름을_거부한다(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError):
            self._실행(tmp_path, name="xapp-비밀값")

    def test_보통_경로는_그대로_만든다(self, tmp_path: Path) -> None:
        코드, 출력 = self._실행(tmp_path, state_dir=str(tmp_path / "상태"))
        assert 코드 == 0
        assert (tmp_path / "봇.json").is_file()
        assert "상태" in 출력


class Test프로필_이름_검사:
    """The name becomes a file name, and the web console takes it straight from the URL."""

    def test_토큰_형태_이름을_거부한다(self) -> None:
        with pytest.raises(ConfigError):
            validate_profile_name("xoxb-비밀값")

    def test_경로_구분자를_거부한다(self) -> None:
        for 이름 in ("../탈출", "가/나", "..", ".숨김", ""):
            with pytest.raises(ConfigError):
                validate_profile_name(이름)

    def test_보통_이름은_통과한다(self) -> None:
        for 이름 in ("봇", "asuka", "bot-2", "bot_2"):
            assert validate_profile_name(이름) == 이름

    @staticmethod
    def _저장가능(tmp_path: Path) -> dict[str, object]:
        """Without a name check, the content must be something that actually gets stored.
        Content that fails validation is never written regardless of the name, so the test
        would run idle.
        """
        return {
            "name": "봇",
            "state_dir": str(tmp_path),
            "work_root": str(tmp_path / "작업"),
            "owner_user_id": "U1",
            "troubleshoot_channel": "C1",
            "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
        }

    def test_보통_이름이면_저장된다(self, tmp_path: Path) -> None:
        assert ProfileEditor([tmp_path]).save("정상이름", self._저장가능(tmp_path)) == []
        assert (tmp_path / "정상이름.json").is_file()

    def test_웹_콘솔이_토큰_이름으로_저장하지_않는다(self, tmp_path: Path) -> None:
        오류 = ProfileEditor([tmp_path]).save("xoxb-비밀값", self._저장가능(tmp_path))
        assert 오류
        assert not list(tmp_path.glob("*.json"))
        assert "xoxb-비밀값" not in " ".join(오류)

    def test_웹_콘솔이_검색_디렉터리_밖에_저장하지_않는다(self, tmp_path: Path) -> None:
        안 = tmp_path / "프로필"
        안.mkdir()
        밖 = tmp_path / "밖.json"
        assert ProfileEditor([안]).save("../밖", self._저장가능(tmp_path))
        assert not 밖.exists()

    def test_웹_콘솔이_디렉터리_밖을_읽지_않는다(self, tmp_path: Path) -> None:
        안 = tmp_path / "프로필"
        안.mkdir()
        (tmp_path / "밖.json").write_text("{}", encoding="utf-8")
        with pytest.raises(ConfigError):
            ProfileEditor([안]).read("../밖")


class Test프로필_목록과_조회:
    def test_조회가_검색_디렉터리_밖을_안_읽는다(self, tmp_path: Path) -> None:
        안 = tmp_path / "프로필"
        안.mkdir()
        (tmp_path / "밖.json").write_text(
            json.dumps(
                {
                    "name": "밖",
                    "state_dir": str(tmp_path),
                    "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError):
            Profile.load("../밖", [안])

    def test_목록이_토큰_형태_파일명을_안_낸다(self, tmp_path: Path) -> None:
        """A hand-placed file can have any name."""
        (tmp_path / "xoxb-비밀값.json").write_text("{}", encoding="utf-8")
        (tmp_path / "정상봇.json").write_text("{}", encoding="utf-8")
        assert Profile.discover([tmp_path]) == ["정상봇"]


class Test프로필_조회_오류:
    def test_검색_경로의_토큰을_가린다(self, tmp_path: Path) -> None:
        """This is before the profile is read, so the value check cannot see it."""
        with pytest.raises(ConfigError) as 잡힌것:
            Profile.load("없는봇", [tmp_path / "xoxb-비밀값"])
        assert "xoxb-비밀값" not in str(잡힌것.value)

    def test_프로필_이름의_토큰도_가린다(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError) as 잡힌것:
            Profile.load("xapp-비밀값", [tmp_path])
        assert "xapp-비밀값" not in str(잡힌것.value)


class Test오류_메시지_가림:
    """There is a path that builds the resolver directly without a profile. Printing the
    path as is in that path's errors would leak the token into the log.
    """

    def test_없는_파일_오류가_경로의_토큰을_가린다(self, tmp_path: Path) -> None:
        비밀경로 = tmp_path / "xoxb-비밀값-cred.json"
        해석기 = CredentialResolver(
            default_path=tmp_path / "credentials.json", configured_path=비밀경로, env={}
        )
        with pytest.raises(ConfigError) as 잡힌것:
            해석기.bot_token()
        assert "xoxb-비밀값" not in str(잡힌것.value)
        assert "***" in str(잡힌것.value)

    def test_권한_오류도_경로의_토큰을_가린다(self, tmp_path: Path) -> None:
        비밀경로 = _자격파일(tmp_path / "xapp-비밀값-cred.json", bot_token="값")
        비밀경로.chmod(0o604)
        해석기 = CredentialResolver(
            default_path=tmp_path / "credentials.json", configured_path=비밀경로, env={}
        )
        with pytest.raises(ConfigError) as 잡힌것:
            해석기.bot_token()
        assert "xapp-비밀값" not in str(잡힌것.value)

    def test_상대경로_거부에서도_가린다(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError) as 잡힌것:
            CredentialResolver(
                default_path=tmp_path / "credentials.json",
                configured_path=Path("xoxb-비밀값/cred.json"),
                env={},
            )
        assert "xoxb-비밀값" not in str(잡힌것.value)


class Test프로필_스키마:
    """A profile JSON points only to a path and cannot hold the token itself.

    .gitignore only reduces accidental commits; it cannot stop forced adds, copies or
    backups, and the web console reads and re-saves the profile JSON, widening the
    exposure surface.
    """

    def _프로필(self, **extra: object) -> dict[str, object]:
        base: dict[str, object] = {
            "name": "봇",
            "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
        }
        base.update(extra)
        return base

    def test_봇_토큰_키를_거부한다(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(bot_token="xoxb-비밀"))

    def test_앱_토큰_키를_거부한다(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(app_token="xapp-비밀"))

    def test_슬랙_토큰_계열_키를_거부한다(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(slack_user_token="xoxc-비밀"))

    def test_대문자_키도_거부한다(self) -> None:
        """SLACK_BOT_TOKEN is a real environment variable name, so it is easy to write it as is."""
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(SLACK_BOT_TOKEN="xoxb-비밀"))

    def test_섞인_대소문자_키도_거부한다(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(Bot_Token="xoxb-비밀"))

    def test_중첩_블록의_토큰_키도_거부한다(self) -> None:
        """settings is preserved as is, so checking only the top level lets a token leak in there.
        """
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(settings={"bot_token": "값"}))

    def test_더_깊은_중첩도_거부한다(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(settings={"슬랙": {"app_token": "값"}}))

    def test_접두사가_없는_토큰_키도_거부한다(self) -> None:
        """user_token, api_token and token are not caught by the prefix list."""
        for key in ("user_token", "api_token", "token"):
            with pytest.raises(ConfigError):
                Profile.from_dict(self._프로필(**{key: "값"}))

    def test_키_이름이_달라도_슬랙_토큰_값을_거부한다(self) -> None:
        """A key-name rule ends once the name changes; the value shape is checked too."""
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(owner_dm="xoxb-비밀"))

    def test_토큰을_키_자리에_붙여넣어도_거부한다(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(settings={"xoxb-비밀": True}))

    def test_목록_안의_토큰_값도_거부한다(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(plugins=["정상", "xapp-비밀"]))

    def test_mcp_서버의_env_키_이름은_막지_않는다(self) -> None:
        """An MCP server has no way to get its credentials other than env. Values shaped
        like a Slack token are rejected anyway.
        """
        서버 = {"깃헙": {"command": "/bin/echo", "env": {"GITHUB_TOKEN": "ghp_값"}}}
        assert Profile.from_dict(self._프로필(mcp_servers=서버)).mcp_servers
        새는것 = {"슬랙": {"command": "/bin/echo", "env": {"X": "xoxb-비밀"}}}
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(mcp_servers=새는것))

    def test_값_가운데_박힌_토큰도_거부한다(self) -> None:
        """Checking only startswith lets a Bearer prefix or URL query through.
        """
        새는것 = {"슬랙": {"command": "/bin/echo", "env": {"X": "Bearer xoxb-비밀값"}}}
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(mcp_servers=새는것))

    def test_URL_쿼리의_토큰도_거부한다(self) -> None:
        서버 = {"원격": {"url": "https://example.com/mcp?access_token=xoxp-비밀값"}}
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(mcp_servers=서버))

    def test_경로에_토큰이_박힌_credentials_file_을_거부한다(self) -> None:
        """A file name built from a token. The value check looks anywhere in the string, so it
        is caught at the profile stage.
        """
        with pytest.raises(ConfigError) as 잡힌것:
            Profile.from_dict(self._프로필(credentials_file="/tmp/xoxb-비밀값-cred.json"))
        assert "xoxb-비밀값" not in str(잡힌것.value)

    def test_중첩_거부_메시지에도_토큰이_안_담긴다(self) -> None:
        with pytest.raises(ConfigError) as 잡힌것:
            Profile.from_dict(self._프로필(settings={"xoxb-비밀": True}))
        assert "xoxb-비밀" not in str(잡힌것.value)

    def test_상대경로를_가리키면_프로필_단계에서_거부한다(self) -> None:
        """Must be filtered when the web console saves a profile. Looking only when the
        resolver is built lets an unbootable profile save successfully.
        """
        with pytest.raises(ConfigError):
            Profile.from_dict(self._프로필(credentials_file="상대/경로.json"))

    def test_거부_메시지에_토큰이_안_담긴다(self) -> None:
        with pytest.raises(ConfigError) as 잡힌것:
            Profile.from_dict(self._프로필(bot_token="xoxb-비밀"))
        assert "xoxb-비밀" not in str(잡힌것.value)

    def test_경로_참조는_받는다(self, tmp_path: Path) -> None:
        프로필 = Profile.from_dict(
            self._프로필(credentials_file=str(tmp_path / "자격.json")),
        )
        assert 프로필.credentials_file == tmp_path / "자격.json"

    def test_경로를_안_적으면_없음이다(self) -> None:
        assert Profile.from_dict(self._프로필()).credentials_file is None

    def test_틸데를_펼친다(self) -> None:
        프로필 = Profile.from_dict(self._프로필(credentials_file="~/자격.json"))
        assert 프로필.credentials_file == Path.home() / "자격.json"

    def test_기본_자격_파일_경로는_상태_디렉터리_안이다(self, tmp_path: Path) -> None:
        프로필 = Profile.from_dict(self._프로필(state_dir=str(tmp_path)))
        assert 프로필.paths.credentials == tmp_path / "credentials.json"


class Test진입점_조립:

    def _프로필(self, tmp_path: Path) -> Profile:
        return Profile.from_dict(
            {
                "name": "봇",
                "state_dir": str(tmp_path),
                "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
            }
        )

    def test_프로필로_해석기를_만든다(self, tmp_path: Path) -> None:
        해석기 = resolver_for(self._프로필(tmp_path), env={})
        _자격파일(tmp_path / "credentials.json", bot_token="파일값")
        assert 해석기.bot_token() == "파일값"

    def test_프로필의_credentials_file_을_따른다(self, tmp_path: Path) -> None:
        따로 = _자격파일(tmp_path / "따로.json", bot_token="지정값")
        프로필 = Profile.from_dict(
            {
                "name": "봇",
                "state_dir": str(tmp_path),
                "credentials_file": str(따로),
                "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
            }
        )
        assert resolver_for(프로필, env={}).bot_token() == "지정값"

    def test_애플리케이션이_자격_파일의_봇_토큰을_쓴다(self, tmp_path: Path) -> None:
        _자격파일(tmp_path / "credentials.json", bot_token="파일봇")
        받은: dict[str, str] = {}

        class 가짜클라이언트:
            def __init__(self, token: str = "") -> None:
                받은["token"] = token

        app = Application.from_profile(
            self._프로필(tmp_path),
            client=가짜클라이언트(),
            env={},
        )
        try:
            assert app.bot_token() == "파일봇"
        finally:
            app.close()

    def test_ingress_가_자격_파일의_앱_토큰을_쓴다(self, tmp_path: Path) -> None:
        _자격파일(tmp_path / "credentials.json", app_token="파일앱")
        assert resolver_for(self._프로필(tmp_path), env={}).app_token() == "파일앱"


class Test명령_안내:
    def test_init_이_자격_파일_자리를_안내한다(self, tmp_path: Path) -> None:
        """No automatic creation. If only an empty file were created, "the file exists" and
        "the token is filled in" could not be told apart.
        """
        out = io.StringIO()
        상태 = tmp_path / "state"
        SlackCliAgent().run(
            ["init", "--name", "봇", "--profile-dir", str(tmp_path), "--state-dir", str(상태)],
            stdout=out,
        )
        assert str(상태 / "credentials.json") in out.getvalue()
        assert not (상태 / "credentials.json").exists()

    def test_ingress_가_자격_파일을_한_번만_읽는다(self, tmp_path: Path) -> None:
        """The cli reads the app token and Application reads the bot token. If each built its
        own resolver, the two tokens would come from different versions if the file changed
        in between.
        """
        _자격파일(tmp_path / "credentials.json", bot_token="봇값", app_token="앱값")
        받은: list[object] = []

        class 가짜앱:
            identity = type("신원", (), {"known": True})()

            def gateway(self) -> object:
                return type("게이트웨이", (), {"start": lambda _s, _t: None})()

            def ingress(self) -> object:
                return type("등록", (), {"register": lambda _s, _g: None})()

            def connection_watch(self) -> None: ...

            def self_restarter(self) -> None:
                return None

            def ingress_services(self, _restarter: object) -> object:
                return contextlib.nullcontext()

            def close(self) -> None: ...

        def 공장(_profile: Profile, resolver: object) -> 가짜앱:
            받은.append(resolver)
            return 가짜앱()

        parser = argparse.ArgumentParser()
        # The gate is not under test here; only the credential resolver handoff is checked.
        command = IngressCommand(공장, preflight_suite_factory=통과하는_suite)
        command.add_arguments(parser)
        프로필_자리 = tmp_path / "프로필자리"
        프로필_자리.mkdir()
        (프로필_자리 / "봇.json").write_text(
            json.dumps(
                {
                    "name": "봇",
                    "state_dir": str(tmp_path),
                    "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
                }
            ),
            encoding="utf-8",
        )
        args = parser.parse_args(["--profile", "봇", "--profile-dir", str(프로필_자리)])
        assert command.execute(args, io.StringIO()) == 0
        # The very resolver that read the app token must be passed on. A new one would reread
        # the file and the two tokens would come from different versions.
        assert 받은 and isinstance(받은[0], CredentialResolver)
        os.remove(tmp_path / "credentials.json")
        assert 받은[0].bot_token() == "봇값"  # type: ignore[attr-defined]

    def test_클라이언트를_안_주면_자격_파일의_봇_토큰으로_만든다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        프로필 = Profile.from_dict(
            {
                "name": "봇",
                "state_dir": str(tmp_path),
                "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
            }
        )
        _자격파일(tmp_path / "credentials.json", bot_token="봇값", app_token="앱값")
        받은: list[str] = []

        class 가짜클라이언트:
            def __init__(self, token: str = "") -> None:
                받은.append(token)

        from slack_cli_agent.core import application as application_module

        monkeypatch.setattr(application_module, "web_client", 가짜클라이언트)
        app = Application.from_profile(프로필, env={})
        try:
            assert 받은 == ["봇값"]
        finally:
            app.close()

    def test_ingress_가_자격_파일에서_앱_토큰을_찾는다(self, tmp_path: Path) -> None:
        프로필 = tmp_path / "봇.json"
        프로필.write_text(
            json.dumps(
                {
                    "name": "봇",
                    "state_dir": str(tmp_path / "state"),
                    "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
                }
            ),
            encoding="utf-8",
        )
        # Add the bot token too; the ingress command checks both at the gate.
        _자격파일(tmp_path / "state" / "credentials.json", bot_token="파일봇", app_token="파일앱")
        받은: list[str] = []

        class 가짜게이트웨이:
            def start(self, token: str) -> None:
                받은.append(token)

        class 가짜앱:
            identity = type("신원", (), {"known": True})()

            def gateway(self) -> 가짜게이트웨이:
                return 가짜게이트웨이()

            def ingress(self) -> object:
                return type("등록", (), {"register": lambda _self, _g: None})()

            def connection_watch(self) -> None:
                pass

            def self_restarter(self) -> None:
                return None

            def ingress_services(self, _restarter: object) -> object:
                return contextlib.nullcontext()

            def close(self) -> None:
                pass

        parser = argparse.ArgumentParser()
        # The gate is not under test here; only the credential resolver handoff is checked.
        command = IngressCommand(
            lambda _profile, _resolver: 가짜앱(), preflight_suite_factory=통과하는_suite
        )
        command.add_arguments(parser)
        args = parser.parse_args(["--profile", "봇", "--profile-dir", str(tmp_path)])
        assert command.execute(args, io.StringIO()) == 0
        assert 받은 == ["파일앱"]


class Test소유자세션클라이언트:
    """Builds an owner-session client from a user token and cookie. None if absent."""

    def _resolver(self, tmp_path, env):
        from slack_cli_agent.slack.credentials import CredentialResolver

        return CredentialResolver(
            default_path=tmp_path / "없는파일.json", configured_path=None, env=env
        )

    def test_사용자_토큰이_없으면_만들지_않는다(self, tmp_path):
        from slack_cli_agent.slack.credentials import owner_session_client

        assert owner_session_client(self._resolver(tmp_path, {})) is None

    def test_토큰과_쿠키를_함께_싣는다(self, tmp_path):
        from slack_cli_agent.slack.credentials import owner_session_client

        client = owner_session_client(
            self._resolver(tmp_path, {"SLACK_USER_TOKEN": "xoxc-1", "SLACK_USER_COOKIE": "xoxd-2"})
        )
        assert client.token == "xoxc-1"
        assert client.headers["Cookie"] == "d=xoxd-2"

    def test_자격_파일의_user_cookie_를_읽는다(self, tmp_path):
        import json as _json
        import os as _os

        from slack_cli_agent.slack.credentials import CredentialResolver

        path = tmp_path / "credentials.json"
        path.write_text(_json.dumps({"bot_token": "xoxb-1", "user_token": "xoxc-1", "user_cookie": "xoxd-2"}))
        _os.chmod(path, 0o600)
        resolver = CredentialResolver(default_path=path, configured_path=None, env={})
        assert resolver.user_cookie() == "xoxd-2"
