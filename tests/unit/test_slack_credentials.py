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
from preflight_support import passing_suite
from slack_sdk import WebClient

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


def _credential_file(path: Path, **tokens: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(tokens), encoding="utf-8")
    path.chmod(0o600)
    return path


def _make_resolver(
    tmp_path: Path, env: dict[str, str] | None = None, file: Path | None = None
) -> CredentialResolver:
    return CredentialResolver(
        default_path=file or tmp_path / "credentials.json",
        configured_path=None,
        env=env or {},
    )


class TestKeychainFallback:
    """Owner session tokens originate in the keychain; fall back to it when the
    credentials file lacks them, or the owner session stays off.
    """

    def _keychain(self, tmp_path: Path, service: str = "shinji/example-slack") -> CredentialResolver:
        read_value = {("shinji/example-slack", "xoxc"): "xoxc-키체인", ("shinji/example-slack", "xoxd"): "xoxd-키체인"}
        return CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=None,
            env={USER_KEYCHAIN_ENV: service} if service else {},
            keychain_reader=lambda s, a: read_value.get((s, a), ""),
        )

    def test_reads_from_keychain_when_not_in_credential_file(self, tmp_path: Path) -> None:
        resolver = self._keychain(tmp_path)
        assert resolver.user_token() == "xoxc-키체인"
        assert resolver.user_cookie() == "xoxd-키체인"

    def test_credential_file_value_precedes_keychain(self, tmp_path: Path) -> None:
        _credential_file(tmp_path / "credentials.json", user_token="파일값")
        resolver = CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=None,
            env={USER_KEYCHAIN_ENV: "shinji/example-slack"},
            keychain_reader=lambda s, a: "키체인값",
        )
        assert resolver.user_token() == "파일값"

    def test_does_not_look_at_keychain_if_no_service_name(self, tmp_path: Path) -> None:
        invocation: list[tuple[str, str]] = []

        def keychain_reader(service: str, account: str) -> str:
            invocation.append((service, account))
            return "키체인값"

        resolver = CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=None,
            env={},
            keychain_reader=keychain_reader,
        )
        assert resolver.user_token() == ""
        assert invocation == []

    def test_bot_token_is_not_read_from_keychain(self, tmp_path: Path) -> None:
        resolver = CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=None,
            env={USER_KEYCHAIN_ENV: "shinji/example-slack"},
            keychain_reader=lambda s, a: "키체인값",
        )
        assert resolver.bot_token() == ""
        assert resolver.app_token() == ""

    def test_keychain_read_blowing_up_still_passes_as_blank_value(self, tmp_path: Path) -> None:
        def raises(service: str, account: str) -> str:
            raise RuntimeError("키체인 잠김")

        resolver = CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=None,
            env={USER_KEYCHAIN_ENV: "shinji/example-slack"},
            keychain_reader=raises,
        )
        assert resolver.user_token() == ""

    def test_missing_item_is_empty_string(self) -> None:
        assert read_keychain_item("shinji/없는서비스-테스트", "없는계정") == ""


class TestPriority:
    def test_the_explicit_argument_comes_first(self, tmp_path: Path) -> None:
        _credential_file(tmp_path / "credentials.json", bot_token="파일값")
        resolver = _make_resolver(tmp_path, env={BOT_TOKEN_ENV: "환경값"})
        assert resolver.bot_token(given="인자값") == "인자값"

    def test_environment_variable_comes_before_the_credential_file(self, tmp_path: Path) -> None:
        _credential_file(tmp_path / "credentials.json", bot_token="파일값")
        assert _make_resolver(tmp_path, env={BOT_TOKEN_ENV: "환경값"}).bot_token() == "환경값"

    def test_if_neither_exists_it_reads_from_the_credential_file(self, tmp_path: Path) -> None:
        _credential_file(tmp_path / "credentials.json", bot_token="파일값")
        assert _make_resolver(tmp_path).bot_token() == "파일값"

    def test_nowhere_found_is_blank_value(self, tmp_path: Path) -> None:
        assert _make_resolver(tmp_path).bot_token() == ""

    def test_selects_separately_per_token(self, tmp_path: Path) -> None:
        """The combination must work: app token passed as an argument, bot token read from the file."""
        _credential_file(tmp_path / "credentials.json", bot_token="파일봇")
        resolver = _make_resolver(tmp_path)
        assert resolver.app_token(given="인자앱") == "인자앱"
        assert resolver.bot_token() == "파일봇"

    def test_empty_argument_is_seen_as_not_chosen(self, tmp_path: Path) -> None:
        _credential_file(tmp_path / "credentials.json", bot_token="파일값")
        assert _make_resolver(tmp_path).bot_token(given="") == "파일값"

    def test_app_token_has_same_order_too(self, tmp_path: Path) -> None:
        _credential_file(tmp_path / "credentials.json", app_token="파일값")
        assert _make_resolver(tmp_path, env={APP_TOKEN_ENV: "환경값"}).app_token() == "환경값"


class TestCredentialFileFormat:
    def test_an_unknown_key_is_rejected(self, tmp_path: Path) -> None:
        _credential_file(tmp_path / "credentials.json", bot_token="값", webhook="다른 것")
        with pytest.raises(ConfigError):
            _make_resolver(tmp_path).bot_token()

    def test_a_non_string_is_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / "credentials.json"
        path.write_text(json.dumps({"bot_token": 1234}), encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(ConfigError):
            _make_resolver(tmp_path).bot_token()

    def test_top_level_not_an_object_is_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / "credentials.json"
        path.write_text(json.dumps(["값"]), encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(ConfigError):
            _make_resolver(tmp_path).bot_token()

    def test_broken_json_is_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / "credentials.json"
        path.write_text("{이건 JSON 이 아니다", encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(ConfigError):
            _make_resolver(tmp_path).bot_token()

    def test_error_carries_neither_token_nor_body(self, tmp_path: Path) -> None:
        path = tmp_path / "credentials.json"
        path.write_text(json.dumps({"bot_token": "xoxb-비밀", "웹훅": "값"}), encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(ConfigError) as captured_item:
            _make_resolver(tmp_path).bot_token()
        assert "xoxb-비밀" not in str(captured_item.value)
        assert str(path) in str(captured_item.value)

    def test_an_unknown_key_name_is_not_put_in_the_error(self, tmp_path: Path) -> None:
        """If a token is pasted into the key slot, printing the key name would send it to the console.
        """
        path = tmp_path / "credentials.json"
        path.write_text(json.dumps({"xoxb-비밀이-키에": "값"}), encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(ConfigError) as captured_item:
            _make_resolver(tmp_path).bot_token()
        assert "xoxb-비밀이-키에" not in str(captured_item.value)
        assert "1개" in str(captured_item.value)

    def test_named_pipe_is_rejected_without_halting_startup(self, tmp_path: Path) -> None:
        """A read-only open blocks until a writer appears. A hang stops startup without a
        single log line, so it opens with O_NONBLOCK.
        """
        path = tmp_path / "credentials.json"
        os.mkfifo(path, 0o600)
        result: list[object] = []

        def reading() -> None:
            try:
                _make_resolver(tmp_path).bot_token()
            except BaseException as exc:  # noqa: BLE001
                result.append(exc)

        # A separate thread so a hang is judged as a failure. Called on the same thread, the
        # test itself never ends and CI dies on timeout.
        thread = threading.Thread(target=reading, daemon=True)
        thread.start()
        thread.join(timeout=5.0)
        assert not thread.is_alive(), "자격 파일 읽기가 멈췄다"
        assert result and isinstance(result[0], ConfigError)
        assert "일반 파일이 아니다" in str(result[0])

    def test_rejects_a_file_that_is_too_large(self, tmp_path: Path) -> None:
        path = tmp_path / "credentials.json"
        path.write_text(json.dumps({"bot_token": "가" * 100_000}), encoding="utf-8")
        path.chmod(0o600)
        with pytest.raises(ConfigError) as captured_item:
            _make_resolver(tmp_path).bot_token()
        # Distinguish this from failing while parsing truncated content, which would leave a wrong reason.
        assert "너무 크다" in str(captured_item.value)

    def test_one_side_token_alone_is_enough(self, tmp_path: Path) -> None:
        _credential_file(tmp_path / "credentials.json", bot_token="값")
        resolver = _make_resolver(tmp_path)
        assert resolver.bot_token() == "값"
        assert resolver.app_token() == ""


class TestFilePermissions:
    def test_rejects_if_another_person_can_read_it(self, tmp_path: Path) -> None:
        path = _credential_file(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o644)
        with pytest.raises(ConfigError):
            _make_resolver(tmp_path).bot_token()

    def test_rejects_even_if_only_the_other_user_bit_is_set(self, tmp_path: Path) -> None:
        """0644 also has the group bit set, so it alone cannot tell whether the other-user bit
        is checked.
        """
        path = _credential_file(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o604)
        with pytest.raises(ConfigError):
            _make_resolver(tmp_path).bot_token()

    def test_rejects_even_if_only_group_bit_is_on(self, tmp_path: Path) -> None:
        path = _credential_file(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o640)
        with pytest.raises(ConfigError):
            _make_resolver(tmp_path).bot_token()

    def test_rejects_even_when_only_execute_bit_is_on(self, tmp_path: Path) -> None:
        path = _credential_file(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o601)
        with pytest.raises(ConfigError):
            _make_resolver(tmp_path).bot_token()

    def test_rejects_when_group_can_read(self, tmp_path: Path) -> None:
        path = _credential_file(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o640)
        with pytest.raises(ConfigError):
            _make_resolver(tmp_path).bot_token()

    def test_read_only_0400_is_accepted(self, tmp_path: Path) -> None:
        """Requiring exactly 0600 would reject stricter settings."""
        path = _credential_file(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o400)
        assert _make_resolver(tmp_path).bot_token() == "값"

    def test_rejects_symbolic_link(self, tmp_path: Path) -> None:
        genuine = _credential_file(tmp_path / "진짜.json", bot_token="값")
        link = tmp_path / "credentials.json"
        link.symlink_to(genuine)
        with pytest.raises(ConfigError):
            _make_resolver(tmp_path).bot_token()

    def test_a_directory_is_rejected(self, tmp_path: Path) -> None:
        (tmp_path / "credentials.json").mkdir()
        with pytest.raises(ConfigError):
            _make_resolver(tmp_path).bot_token()

    def test_does_not_look_at_the_file_at_all_when_there_is_an_environment_variable(self, tmp_path: Path) -> None:
        """Existing operation must not fail to start because of the credentials file."""
        path = _credential_file(tmp_path / "credentials.json", bot_token="값")
        path.chmod(0o666)
        assert _make_resolver(tmp_path, env={BOT_TOKEN_ENV: "환경값"}).bot_token() == "환경값"


class TestFileAbsence:
    def test_blank_value_when_not_in_default_slot(self, tmp_path: Path) -> None:
        """Right after install there is no credentials file; that is not a config error."""
        assert _make_resolver(tmp_path).bot_token() == ""

    def test_error_when_the_file_the_profile_points_to_is_missing(self, tmp_path: Path) -> None:
        """If the operator wrote a path and the file is missing, it is a config error."""
        resolver = CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=tmp_path / "없는파일.json",
            env={},
        )
        with pytest.raises(ConfigError):
            resolver.bot_token()

    def test_looks_at_the_file_the_profile_points_to_before_the_default(self, tmp_path: Path) -> None:
        _credential_file(tmp_path / "credentials.json", bot_token="기본값")
        _credential_file(tmp_path / "따로.json", bot_token="지정값")
        resolver = CredentialResolver(
            default_path=tmp_path / "credentials.json",
            configured_path=tmp_path / "따로.json",
            env={},
        )
        assert resolver.bot_token() == "지정값"

    def test_errors_if_it_points_to_relative_path(self, tmp_path: Path) -> None:
        """Profile does not hold the original file path, so a baseline cannot be set."""
        with pytest.raises(ConfigError):
            CredentialResolver(
                default_path=tmp_path / "credentials.json",
                configured_path=Path("상대/경로.json"),
                env={},
            )


class TestReadsFileOnlyOnce:
    def test_opens_the_file_only_once_even_when_reading_two_tokens(self, tmp_path: Path) -> None:
        """Reading twice makes the bot token and app token disagree if the file changes between reads."""
        path = _credential_file(tmp_path / "credentials.json", bot_token="봇", app_token="앱")
        resolver = _make_resolver(tmp_path)
        assert resolver.bot_token() == "봇"
        os.remove(path)
        assert resolver.app_token() == "앱"


class TestSlackCredentialsValues:
    def test_missing_token_is_empty_string(self) -> None:
        assert SlackCredentials().bot_token == ""
        assert SlackCredentials().app_token == ""


class TestTokenFormDetection:
    def test_workflow_token_is_also_rejected(self) -> None:
        """xwfp is an official Slack token prefix that the regex lacked."""
        with pytest.raises(ConfigError):
            Profile.from_dict(
                {
                    "name": "봇",
                    "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
                    "owner_dm": "xwfp-비밀값",
                }
            )

    def test_all_known_prefixes_are_checked(self) -> None:
        for prefix in (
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
            assert contains_secret(f"{prefix}-비밀값"), prefix

    def test_leaves_similar_strings_alone(self) -> None:
        assert not contains_secret("xoxb")
        assert not contains_secret("보통 문장이다")
        assert redact("보통 경로/파일.json") == "보통 경로/파일.json"


class TestInitCommand:
    """state_dir goes into the profile JSON as is. Not blocking it before writing bypasses
    the profile value check.
    """

    def _execution(self, tmp_path: Path, **argument: str) -> tuple[int, str]:
        parser = argparse.ArgumentParser()
        command = InitCommand()
        command.add_arguments(parser)
        raw = [
            "--name",
            argument.get("name", "봇"),
            "--profile-dir",
            argument.get("profile_dir", str(tmp_path)),
        ]
        if "state_dir" in argument:
            raw += ["--state-dir", argument["state_dir"]]
        output = io.StringIO()
        return command.execute(parser.parse_args(raw), output), output.getvalue()

    def test_rejects_state_directory_with_embedded_token(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError) as captured_item:
            self._execution(tmp_path, state_dir=str(tmp_path / "xoxb-비밀값"))
        assert "xoxb-비밀값" not in str(captured_item.value)
        assert not list(tmp_path.glob("*.json"))

    def test_rejects_name_with_embedded_token(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError):
            self._execution(tmp_path, name="xapp-비밀값")

    def test_normal_path_is_built_as_is(self, tmp_path: Path) -> None:
        code, output = self._execution(tmp_path, state_dir=str(tmp_path / "상태"))
        assert code == 0
        assert (tmp_path / "봇.json").is_file()
        assert "상태" in output


class TestProfileNameCheck:
    """The name becomes a file name, and the web console takes it straight from the URL."""

    def test_rejects_token_shaped_name(self) -> None:
        with pytest.raises(ConfigError):
            validate_profile_name("xoxb-비밀값")

    def test_rejects_path_separator(self) -> None:
        for name in ("../탈출", "가/나", "..", ".숨김", ""):
            with pytest.raises(ConfigError):
                validate_profile_name(name)

    def test_normal_name_passes_through(self) -> None:
        for name in ("봇", "asuka", "bot-2", "bot_2"):
            assert validate_profile_name(name) == name

    @staticmethod
    def _storable(tmp_path: Path) -> dict[str, object]:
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

    def test_normal_name_is_stored(self, tmp_path: Path) -> None:
        assert ProfileEditor([tmp_path]).save("정상이름", self._storable(tmp_path)) == []
        assert (tmp_path / "정상이름.json").is_file()

    def test_web_console_does_not_save_under_token_name(self, tmp_path: Path) -> None:
        error = ProfileEditor([tmp_path]).save("xoxb-비밀값", self._storable(tmp_path))
        assert error
        assert not list(tmp_path.glob("*.json"))
        assert "xoxb-비밀값" not in " ".join(error)

    def test_web_console_does_not_save_outside_search_directory(self, tmp_path: Path) -> None:
        busy_timeout_ms = tmp_path / "프로필"
        busy_timeout_ms.mkdir()
        outer_file = tmp_path / "밖.json"
        assert ProfileEditor([busy_timeout_ms]).save("../밖", self._storable(tmp_path))
        assert not outer_file.exists()

    def test_web_console_does_not_read_outside_directory(self, tmp_path: Path) -> None:
        busy_timeout_ms = tmp_path / "프로필"
        busy_timeout_ms.mkdir()
        (tmp_path / "밖.json").write_text("{}", encoding="utf-8")
        with pytest.raises(ConfigError):
            ProfileEditor([busy_timeout_ms]).read("../밖")


class TestProfileListAndLookup:
    def test_the_lookup_does_not_read_outside_the_search_directory(self, tmp_path: Path) -> None:
        busy_timeout_ms = tmp_path / "프로필"
        busy_timeout_ms.mkdir()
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
            Profile.load("../밖", [busy_timeout_ms])

    def test_the_list_does_not_produce_token_shaped_filenames(self, tmp_path: Path) -> None:
        """A hand-placed file can have any name."""
        (tmp_path / "xoxb-비밀값.json").write_text("{}", encoding="utf-8")
        (tmp_path / "정상봇.json").write_text("{}", encoding="utf-8")
        assert Profile.discover([tmp_path]) == ["정상봇"]


class TestProfileLookupError:
    def test_masks_token_in_search_path(self, tmp_path: Path) -> None:
        """This is before the profile is read, so the value check cannot see it."""
        with pytest.raises(ConfigError) as captured_item:
            Profile.load("없는봇", [tmp_path / "xoxb-비밀값"])
        assert "xoxb-비밀값" not in str(captured_item.value)

    def test_masks_the_token_in_the_profile_name_too(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError) as captured_item:
            Profile.load("xapp-비밀값", [tmp_path])
        assert "xapp-비밀값" not in str(captured_item.value)


class TestErrorMessageMasking:
    """There is a path that builds the resolver directly without a profile. Printing the
    path as is in that path's errors would leak the token into the log.
    """

    def test_missing_file_error_masks_token_in_path(self, tmp_path: Path) -> None:
        secret_path = tmp_path / "xoxb-비밀값-cred.json"
        resolver = CredentialResolver(
            default_path=tmp_path / "credentials.json", configured_path=secret_path, env={}
        )
        with pytest.raises(ConfigError) as captured_item:
            resolver.bot_token()
        assert "xoxb-비밀값" not in str(captured_item.value)
        assert "***" in str(captured_item.value)

    def test_permission_error_also_masks_token_in_path(self, tmp_path: Path) -> None:
        secret_path = _credential_file(tmp_path / "xapp-비밀값-cred.json", bot_token="값")
        secret_path.chmod(0o604)
        resolver = CredentialResolver(
            default_path=tmp_path / "credentials.json", configured_path=secret_path, env={}
        )
        with pytest.raises(ConfigError) as captured_item:
            resolver.bot_token()
        assert "xapp-비밀값" not in str(captured_item.value)

    def test_masks_also_in_relative_path_rejection(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError) as captured_item:
            CredentialResolver(
                default_path=tmp_path / "credentials.json",
                configured_path=Path("xoxb-비밀값/cred.json"),
                env={},
            )
        assert "xoxb-비밀값" not in str(captured_item.value)


class TestProfileSchema:
    """A profile JSON points only to a path and cannot hold the token itself.

    .gitignore only reduces accidental commits; it cannot stop forced adds, copies or
    backups, and the web console reads and re-saves the profile JSON, widening the
    exposure surface.
    """

    def _profile(self, **extra: object) -> dict[str, object]:
        base: dict[str, object] = {
            "name": "봇",
            "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
        }
        base.update(extra)
        return base

    def test_rejects_bot_token_key(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(bot_token="xoxb-비밀"))

    def test_app_token_key_is_rejected(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(app_token="xapp-비밀"))

    def test_rejects_slack_token_family_key(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(slack_user_token="xoxc-비밀"))

    def test_an_uppercase_key_is_also_rejected(self) -> None:
        """SLACK_BOT_TOKEN is a real environment variable name, so it is easy to write it as is."""
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(SLACK_BOT_TOKEN="xoxb-비밀"))

    def test_mixed_case_key_is_also_rejected(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(Bot_Token="xoxb-비밀"))

    def test_a_token_key_in_a_nested_block_is_also_rejected(self) -> None:
        """settings is preserved as is, so checking only the top level lets a token leak in there.
        """
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(settings={"bot_token": "값"}))

    def test_deeper_nesting_is_also_rejected(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(settings={"슬랙": {"app_token": "값"}}))

    def test_a_token_key_without_a_prefix_is_also_rejected(self) -> None:
        """user_token, api_token and token are not caught by the prefix list."""
        for key in ("user_token", "api_token", "token"):
            with pytest.raises(ConfigError):
                Profile.from_dict(self._profile(**{key: "값"}))

    def test_rejects_slack_token_value_even_under_different_key_name(self) -> None:
        """A key-name rule ends once the name changes; the value shape is checked too."""
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(owner_dm="xoxb-비밀"))

    def test_rejects_token_pasted_into_key_slot(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(settings={"xoxb-비밀": True}))

    def test_a_token_value_inside_a_list_is_also_rejected(self) -> None:
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(plugins=["정상", "xapp-비밀"]))

    def test_mcp_server_env_key_names_are_not_blocked(self) -> None:
        """An MCP server has no way to get its credentials other than env. Values shaped
        like a Slack token are rejected anyway.
        """
        server = {"깃헙": {"command": "/bin/echo", "env": {"GITHUB_TOKEN": "ghp_값"}}}
        assert Profile.from_dict(self._profile(mcp_servers=server)).mcp_servers
        leaking_item = {"슬랙": {"command": "/bin/echo", "env": {"X": "xoxb-비밀"}}}
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(mcp_servers=leaking_item))

    def test_token_embedded_in_the_middle_of_a_value_is_also_rejected(self) -> None:
        """Checking only startswith lets a Bearer prefix or URL query through.
        """
        leaking_item = {"슬랙": {"command": "/bin/echo", "env": {"X": "Bearer xoxb-비밀값"}}}
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(mcp_servers=leaking_item))

    def test_token_in_url_query_also_rejected(self) -> None:
        server = {"원격": {"url": "https://example.com/mcp?access_token=xoxp-비밀값"}}
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(mcp_servers=server))

    def test_rejects_credentials_file_with_token_embedded_in_path(self) -> None:
        """A file name built from a token. The value check looks anywhere in the string, so it
        is caught at the profile stage.
        """
        with pytest.raises(ConfigError) as captured_item:
            Profile.from_dict(self._profile(credentials_file="/tmp/xoxb-비밀값-cred.json"))
        assert "xoxb-비밀값" not in str(captured_item.value)

    def test_a_nested_rejection_message_also_carries_no_token(self) -> None:
        with pytest.raises(ConfigError) as captured_item:
            Profile.from_dict(self._profile(settings={"xoxb-비밀": True}))
        assert "xoxb-비밀" not in str(captured_item.value)

    def test_rejects_at_profile_stage_if_it_points_to_relative_path(self) -> None:
        """Must be filtered when the web console saves a profile. Looking only when the
        resolver is built lets an unbootable profile save successfully.
        """
        with pytest.raises(ConfigError):
            Profile.from_dict(self._profile(credentials_file="상대/경로.json"))

    def test_rejection_message_carries_no_token(self) -> None:
        with pytest.raises(ConfigError) as captured_item:
            Profile.from_dict(self._profile(bot_token="xoxb-비밀"))
        assert "xoxb-비밀" not in str(captured_item.value)

    def test_accepts_path_reference(self, tmp_path: Path) -> None:
        profile = Profile.from_dict(
            self._profile(credentials_file=str(tmp_path / "자격.json")),
        )
        assert profile.credentials_file == tmp_path / "자격.json"

    def test_not_writing_a_path_means_absence(self) -> None:
        assert Profile.from_dict(self._profile()).credentials_file is None

    def test_expands_tilde(self) -> None:
        profile = Profile.from_dict(self._profile(credentials_file="~/자격.json"))
        assert profile.credentials_file == Path.home() / "자격.json"

    def test_default_credential_file_path_is_inside_state_directory(self, tmp_path: Path) -> None:
        profile = Profile.from_dict(self._profile(state_dir=str(tmp_path)))
        assert profile.paths.credentials == tmp_path / "credentials.json"


class TestEntryPointAssembly:

    def _profile(self, tmp_path: Path) -> Profile:
        return Profile.from_dict(
            {
                "name": "봇",
                "state_dir": str(tmp_path),
                "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
            }
        )

    def test_builds_a_resolver_from_the_profile(self, tmp_path: Path) -> None:
        resolver = resolver_for(self._profile(tmp_path), env={})
        _credential_file(tmp_path / "credentials.json", bot_token="파일값")
        assert resolver.bot_token() == "파일값"

    def test_follows_the_profile_credentials_file(self, tmp_path: Path) -> None:
        separately = _credential_file(tmp_path / "따로.json", bot_token="지정값")
        profile = Profile.from_dict(
            {
                "name": "봇",
                "state_dir": str(tmp_path),
                "credentials_file": str(separately),
                "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
            }
        )
        assert resolver_for(profile, env={}).bot_token() == "지정값"

    def test_application_uses_bot_token_from_credential_file(self, tmp_path: Path) -> None:
        _credential_file(tmp_path / "credentials.json", bot_token="파일봇")
        received: dict[str, str] = {}

        class fake_client:
            def __init__(self, token: str = "") -> None:
                received["token"] = token

        app = Application.from_profile(
            self._profile(tmp_path),
            client=fake_client(),
            env={},
        )
        try:
            assert app.bot_token() == "파일봇"
        finally:
            app.close()

    def test_ingress_uses_the_app_token_from_the_credential_file(self, tmp_path: Path) -> None:
        _credential_file(tmp_path / "credentials.json", app_token="파일앱")
        assert resolver_for(self._profile(tmp_path), env={}).app_token() == "파일앱"


class TestCommandGuidance:
    def test_init_guides_to_the_credential_file_slot(self, tmp_path: Path) -> None:
        """No automatic creation. If only an empty file were created, "the file exists" and
        "the token is filled in" could not be told apart.
        """
        out = io.StringIO()
        state = tmp_path / "state"
        SlackCliAgent().run(
            ["init", "--name", "봇", "--profile-dir", str(tmp_path), "--state-dir", str(state)],
            stdout=out,
        )
        assert str(state / "credentials.json") in out.getvalue()
        assert not (state / "credentials.json").exists()

    def test_ingress_reads_the_credential_file_only_once(self, tmp_path: Path) -> None:
        """The cli reads the app token and Application reads the bot token. If each built its
        own resolver, the two tokens would come from different versions if the file changed
        in between.
        """
        _credential_file(tmp_path / "credentials.json", bot_token="봇값", app_token="앱값")
        received: list[object] = []

        class fake_app:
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

        def factory(_profile: Profile, resolver: object) -> fake_app:
            received.append(resolver)
            return fake_app()

        parser = argparse.ArgumentParser()
        # The gate is not under test here; only the credential resolver handoff is checked.
        command = IngressCommand(factory, preflight_suite_factory=passing_suite)
        command.add_arguments(parser)
        profile_slot = tmp_path / "프로필자리"
        profile_slot.mkdir()
        (profile_slot / "봇.json").write_text(
            json.dumps(
                {
                    "name": "봇",
                    "state_dir": str(tmp_path),
                    "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
                }
            ),
            encoding="utf-8",
        )
        args = parser.parse_args(["--profile", "봇", "--profile-dir", str(profile_slot)])
        assert command.execute(args, io.StringIO()) == 0
        # The very resolver that read the app token must be passed on. A new one would reread
        # the file and the two tokens would come from different versions.
        assert received and isinstance(received[0], CredentialResolver)
        os.remove(tmp_path / "credentials.json")
        assert received[0].bot_token() == "봇값"  # type: ignore[attr-defined]

    def test_no_client_given_builds_from_bot_token_in_credential_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profile = Profile.from_dict(
            {
                "name": "봇",
                "state_dir": str(tmp_path),
                "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
            }
        )
        _credential_file(tmp_path / "credentials.json", bot_token="봇값", app_token="앱값")
        received: list[str] = []

        class fake_client:
            def __init__(self, token: str = "") -> None:
                received.append(token)

        from slack_cli_agent.core import application as application_module

        monkeypatch.setattr(application_module, "web_client", fake_client)
        app = Application.from_profile(profile, env={})
        try:
            assert received == ["봇값"]
        finally:
            app.close()

    def test_ingress_finds_the_app_token_in_the_credential_file(self, tmp_path: Path) -> None:
        profile = tmp_path / "봇.json"
        profile.write_text(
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
        _credential_file(tmp_path / "state" / "credentials.json", bot_token="파일봇", app_token="파일앱")
        received: list[str] = []

        class fake_gateway:
            def start(self, token: str) -> None:
                received.append(token)

        class fake_app:
            identity = type("신원", (), {"known": True})()

            def gateway(self) -> fake_gateway:
                return fake_gateway()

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
            lambda _profile, _resolver: fake_app(), preflight_suite_factory=passing_suite
        )
        command.add_arguments(parser)
        args = parser.parse_args(["--profile", "봇", "--profile-dir", str(tmp_path)])
        assert command.execute(args, io.StringIO()) == 0
        assert received == ["파일앱"]


class TestOwnerSessionClient:
    """Builds an owner-session client from a user token and cookie. None if absent."""

    def _resolver(self, tmp_path, env):
        from slack_cli_agent.slack.credentials import CredentialResolver

        return CredentialResolver(
            default_path=tmp_path / "없는파일.json", configured_path=None, env=env
        )

    def test_does_not_make_if_no_user_token(self, tmp_path):
        from slack_cli_agent.slack.credentials import owner_session_client

        assert owner_session_client(self._resolver(tmp_path, {})) is None

    def test_carries_token_and_cookie_together(self, tmp_path):
        from slack_cli_agent.slack.credentials import owner_session_client

        client = owner_session_client(
            self._resolver(tmp_path, {"SLACK_USER_TOKEN": "xoxc-1", "SLACK_USER_COOKIE": "xoxd-2"})
        )
        assert isinstance(client, WebClient)
        assert client.token == "xoxc-1"
        assert client.headers["Cookie"] == "d=xoxd-2"

    def test_reads_user_cookie_of_credential_file(self, tmp_path):
        import json as _json
        import os as _os

        from slack_cli_agent.slack.credentials import CredentialResolver

        path = tmp_path / "credentials.json"
        path.write_text(_json.dumps({"bot_token": "xoxb-1", "user_token": "xoxc-1", "user_cookie": "xoxd-2"}))
        _os.chmod(path, 0o600)
        resolver = CredentialResolver(default_path=path, configured_path=None, env={})
        assert resolver.user_cookie() == "xoxd-2"
