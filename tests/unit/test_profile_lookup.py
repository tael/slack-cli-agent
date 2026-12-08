"""Default profile search path: env var, then user config dir, then cwd last."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from collections.abc import Sequence
from pathlib import Path

import pytest

from slack_cli_agent.cli import SlackCliAgent, WebCommand
from slack_cli_agent.config.paths import (
    PROFILE_DIR_ENV,
    default_profile_dirs,
    default_profile_write_dir,
    user_profile_dir,
)
from slack_cli_agent.config.profile import Profile
from slack_cli_agent.core.errors import ConfigError


class TestSearchPathOrder:
    def test_environment_variable_comes_first(self) -> None:
        dirs = default_profile_dirs(
            env={PROFILE_DIR_ENV: "/tmp/개인프로필"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs[0] == Path("/tmp/개인프로필")

    def test_environment_variable_accepts_several_paths(self) -> None:
        dirs = default_profile_dirs(
            env={PROFILE_DIR_ENV: "/a:/b"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs[:2] == (Path("/a"), Path("/b"))

    def test_discards_blank_fragments_of_the_environment_variable(self) -> None:
        dirs = default_profile_dirs(
            env={PROFILE_DIR_ENV: "/a::"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs[0] == Path("/a")
        assert Path("") not in dirs

    def test_user_config_directory_comes_first_when_there_is_no_environment_variable(self) -> None:
        dirs = default_profile_dirs(env={}, home=Path("/home/x"), cwd=Path("/work"))
        assert dirs[0] == Path("/home/x/.config/slack-cli-agent/profiles")

    def test_current_directory_remains_at_the_very_end(self) -> None:
        """Keeps the existing habit of launching from inside the repo working."""
        dirs = default_profile_dirs(env={}, home=Path("/home/x"), cwd=Path("/work"))
        assert dirs[-1] == Path("/work")

    def test_follows_xdg_config_home(self) -> None:
        dirs = default_profile_dirs(
            env={"XDG_CONFIG_HOME": "/xdg"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs[0] == Path("/xdg/slack-cli-agent/profiles")

    def test_relative_xdg_config_home_is_ignored(self) -> None:
        """The XDG spec requires ignoring XDG_CONFIG_HOME when it is not an absolute path."""
        dirs = default_profile_dirs(
            env={"XDG_CONFIG_HOME": "상대"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs[0] == Path("/home/x/.config/slack-cli-agent/profiles")

    def test_expands_tilde(self) -> None:
        dirs = default_profile_dirs(
            env={PROFILE_DIR_ENV: "~/프로필"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs[0] == Path.home() / "프로필"

    def test_a_duplicate_path_is_added_only_once(self) -> None:
        dirs = default_profile_dirs(
            env={PROFILE_DIR_ENV: "/work"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs.count(Path("/work")) == 1


class TestWriteLocation:
    def test_writes_to_the_first_path_of_the_environment_variable(self) -> None:
        assert default_profile_write_dir(
            env={PROFILE_DIR_ENV: "/a:/b"}, home=Path("/home/x"),
        ) == Path("/a")

    def test_it_is_the_user_config_directory_when_there_is_no_environment_variable(self) -> None:
        """Writing into the cwd, which is searched last, lets another profile shadow what init made."""
        assert default_profile_write_dir(env={}, home=Path("/home/x")) == Path(
            "/home/x/.config/slack-cli-agent/profiles"
        )

    def test_write_slot_is_within_the_search_path(self) -> None:
        env = {PROFILE_DIR_ENV: "/a:/b"}
        assert default_profile_write_dir(env=env, home=Path("/home/x")) in default_profile_dirs(
            env=env, home=Path("/home/x"), cwd=Path("/work"),
        )


class TestUserSettingsDirectory:
    def test_creates_the_path(self) -> None:
        assert user_profile_dir(env={}, home=Path("/home/x")) == Path(
            "/home/x/.config/slack-cli-agent/profiles"
        )


class TestEntryPointAssembly:
    """All three entry points must use the same default search path, not just define it."""

    def test_preflight_finds_the_profile_in_the_env_var(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        profiles = tmp_path / "프로필"
        profiles.mkdir()
        (profiles / "봇.json").write_text(
            json.dumps(_skeleton(tmp_path / "state")), encoding="utf-8",
        )
        vacancy = tmp_path / "빈자리"
        vacancy.mkdir()
        monkeypatch.setenv(PROFILE_DIR_ENV, str(profiles))
        monkeypatch.chdir(vacancy)
        out = io.StringIO()
        code = SlackCliAgent().run(["preflight", "--profile", "봇"], stdout=out)
        # The checks may pass or fail; a profile that is not found exits 2 and prints no report.
        assert code != 2, out.getvalue()
        assert "기동" in out.getvalue()

    def test_init_writes_to_the_first_path_of_the_env_var(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        goal = tmp_path / "설정자리"
        monkeypatch.setenv(PROFILE_DIR_ENV, f"{goal}{os.pathsep}{tmp_path / '뒤'}")
        monkeypatch.chdir(tmp_path)
        out = io.StringIO()
        code = SlackCliAgent().run(
            ["init", "--name", "봇", "--state-dir", str(tmp_path / "state")], stdout=out,
        )
        assert code == 0
        assert (goal / "봇.json").is_file()
        assert not (tmp_path / "봇.json").exists()

    def test_web_uses_the_same_search_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(PROFILE_DIR_ENV, str(tmp_path / "프로필"))
        monkeypatch.chdir(tmp_path)
        received: list[Sequence[Path]] = []

        class fake_server:
            port = 1

            def start(self) -> None:
                received.append(search_path)
                raise KeyboardInterrupt

            def serve_forever(self) -> None:
                pass

            def stop(self) -> None:
                pass

        search_path: Sequence[Path] = ()

        def factory(dirs: Sequence[Path], port: int) -> fake_server:
            nonlocal search_path
            search_path = dirs
            return fake_server()

        command = WebCommand(factory)
        parser = argparse.ArgumentParser()
        command.add_arguments(parser)
        args = parser.parse_args([])
        with contextlib.suppress(KeyboardInterrupt):
            command.execute(args, io.StringIO())
        assert search_path[0] == tmp_path / "프로필"
        assert search_path[-1] == tmp_path


class TestReadFailureNamesTheFile:
    """With profiles spread over several search paths, an error that names no file is unfixable."""

    def test_missing_value_gives_the_profile_path_together(self, tmp_path: Path) -> None:
        path = tmp_path / "봇.json"
        path.write_text(
            json.dumps({"name": "봇", "primary_engine": {"type": "claude", "binary": "/bin/echo"}}),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError) as captured_item:
            Profile.load("봇", [tmp_path])
        phrase = str(captured_item.value)
        assert str(path) in phrase, phrase
        assert "model" in phrase, phrase

    def test_broken_json_raises_config_error(self, tmp_path: Path) -> None:
        """A bare JSONDecodeError would reach the user as a full traceback."""
        path = tmp_path / "봇.json"
        path.write_text("{", encoding="utf-8")
        with pytest.raises(ConfigError) as captured_item:
            Profile.load("봇", [tmp_path])
        assert str(path) in str(captured_item.value)

    def test_running_preflight_with_a_broken_profile_blocks_with_one_line_not_a_traceback(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "봇.json").write_text("{", encoding="utf-8")
        out = io.StringIO()
        result = SlackCliAgent().run(
            ["preflight", "--profile", "봇", "--profile-dir", str(tmp_path)], stdout=out
        )
        assert result != 0



def _skeleton(state_dir: Path) -> dict[str, object]:
    return {
        "name": "봇",
        "state_dir": str(state_dir),
        "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
    }
