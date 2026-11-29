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


class Test검색_경로_순서:
    def test_환경변수가_맨_앞이다(self) -> None:
        dirs = default_profile_dirs(
            env={PROFILE_DIR_ENV: "/tmp/개인프로필"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs[0] == Path("/tmp/개인프로필")

    def test_환경변수는_여러_경로를_받는다(self) -> None:
        dirs = default_profile_dirs(
            env={PROFILE_DIR_ENV: "/a:/b"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs[:2] == (Path("/a"), Path("/b"))

    def test_환경변수의_빈_조각은_버린다(self) -> None:
        dirs = default_profile_dirs(
            env={PROFILE_DIR_ENV: "/a::"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs[0] == Path("/a")
        assert Path("") not in dirs

    def test_환경변수가_없으면_사용자_설정_디렉터리가_앞이다(self) -> None:
        dirs = default_profile_dirs(env={}, home=Path("/home/x"), cwd=Path("/work"))
        assert dirs[0] == Path("/home/x/.config/slack-cli-agent/profiles")

    def test_현재_디렉터리가_맨_뒤에_남는다(self) -> None:
        """Keeps the existing habit of launching from inside the repo working."""
        dirs = default_profile_dirs(env={}, home=Path("/home/x"), cwd=Path("/work"))
        assert dirs[-1] == Path("/work")

    def test_XDG_CONFIG_HOME_을_따른다(self) -> None:
        dirs = default_profile_dirs(
            env={"XDG_CONFIG_HOME": "/xdg"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs[0] == Path("/xdg/slack-cli-agent/profiles")

    def test_XDG_CONFIG_HOME_이_상대경로면_무시한다(self) -> None:
        """The XDG spec requires ignoring XDG_CONFIG_HOME when it is not an absolute path."""
        dirs = default_profile_dirs(
            env={"XDG_CONFIG_HOME": "상대"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs[0] == Path("/home/x/.config/slack-cli-agent/profiles")

    def test_틸데를_펼친다(self) -> None:
        dirs = default_profile_dirs(
            env={PROFILE_DIR_ENV: "~/프로필"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs[0] == Path.home() / "프로필"

    def test_중복_경로는_한_번만_넣는다(self) -> None:
        dirs = default_profile_dirs(
            env={PROFILE_DIR_ENV: "/work"}, home=Path("/home/x"), cwd=Path("/work"),
        )
        assert dirs.count(Path("/work")) == 1


class Test쓰기_자리:
    def test_환경변수의_첫_경로에_쓴다(self) -> None:
        assert default_profile_write_dir(
            env={PROFILE_DIR_ENV: "/a:/b"}, home=Path("/home/x"),
        ) == Path("/a")

    def test_환경변수가_없으면_사용자_설정_디렉터리다(self) -> None:
        """Writing into the cwd, which is searched last, lets another profile shadow what init made."""
        assert default_profile_write_dir(env={}, home=Path("/home/x")) == Path(
            "/home/x/.config/slack-cli-agent/profiles"
        )

    def test_쓰기_자리가_검색_경로_안에_있다(self) -> None:
        env = {PROFILE_DIR_ENV: "/a:/b"}
        assert default_profile_write_dir(env=env, home=Path("/home/x")) in default_profile_dirs(
            env=env, home=Path("/home/x"), cwd=Path("/work"),
        )


class Test사용자_설정_디렉터리:
    def test_경로를_만든다(self) -> None:
        assert user_profile_dir(env={}, home=Path("/home/x")) == Path(
            "/home/x/.config/slack-cli-agent/profiles"
        )


class Test진입점_조립:
    """All three entry points must use the same default search path, not just define it."""

    def test_preflight_가_환경변수의_프로필을_찾는다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        프로필들 = tmp_path / "프로필"
        프로필들.mkdir()
        (프로필들 / "봇.json").write_text(
            json.dumps(_뼈대(tmp_path / "state")), encoding="utf-8",
        )
        빈자리 = tmp_path / "빈자리"
        빈자리.mkdir()
        monkeypatch.setenv(PROFILE_DIR_ENV, str(프로필들))
        monkeypatch.chdir(빈자리)
        out = io.StringIO()
        code = SlackCliAgent().run(["preflight", "--profile", "봇"], stdout=out)
        # The checks may pass or fail; a profile that is not found exits 2 and prints no report.
        assert code != 2, out.getvalue()
        assert "기동" in out.getvalue()

    def test_init_이_환경변수의_첫_경로에_쓴다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        목표 = tmp_path / "설정자리"
        monkeypatch.setenv(PROFILE_DIR_ENV, f"{목표}{os.pathsep}{tmp_path / '뒤'}")
        monkeypatch.chdir(tmp_path)
        out = io.StringIO()
        code = SlackCliAgent().run(
            ["init", "--name", "봇", "--state-dir", str(tmp_path / "state")], stdout=out,
        )
        assert code == 0
        assert (목표 / "봇.json").is_file()
        assert not (tmp_path / "봇.json").exists()

    def test_web_이_같은_검색_경로를_쓴다(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(PROFILE_DIR_ENV, str(tmp_path / "프로필"))
        monkeypatch.chdir(tmp_path)
        받은: list[Sequence[Path]] = []

        class 가짜서버:
            port = 1

            def start(self) -> None:
                받은.append(검색경로)
                raise KeyboardInterrupt

            def serve_forever(self) -> None:
                pass

            def stop(self) -> None:
                pass

        검색경로: Sequence[Path] = ()

        def factory(dirs: Sequence[Path], port: int) -> 가짜서버:
            nonlocal 검색경로
            검색경로 = dirs
            return 가짜서버()

        command = WebCommand(factory)
        parser = argparse.ArgumentParser()
        command.add_arguments(parser)
        args = parser.parse_args([])
        with contextlib.suppress(KeyboardInterrupt):
            command.execute(args, io.StringIO())
        assert 검색경로[0] == tmp_path / "프로필"
        assert 검색경로[-1] == tmp_path


class Test읽기_실패는_어느_파일인지_알려준다:
    """With profiles spread over several search paths, an error that names no file is unfixable."""

    def test_값이_빠지면_프로필_경로를_함께_낸다(self, tmp_path: Path) -> None:
        경로 = tmp_path / "봇.json"
        경로.write_text(
            json.dumps({"name": "봇", "primary_engine": {"type": "claude", "binary": "/bin/echo"}}),
            encoding="utf-8",
        )
        with pytest.raises(ConfigError) as 잡힌것:
            Profile.load("봇", [tmp_path])
        문구 = str(잡힌것.value)
        assert str(경로) in 문구, 문구
        assert "model" in 문구, 문구

    def test_JSON_이_깨졌으면_ConfigError_로_낸다(self, tmp_path: Path) -> None:
        """A bare JSONDecodeError would reach the user as a full traceback."""
        경로 = tmp_path / "봇.json"
        경로.write_text("{", encoding="utf-8")
        with pytest.raises(ConfigError) as 잡힌것:
            Profile.load("봇", [tmp_path])
        assert str(경로) in str(잡힌것.value)

    def test_깨진_프로필로_preflight_를_돌리면_역추적이_아니라_한_줄로_막힌다(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "봇.json").write_text("{", encoding="utf-8")
        out = io.StringIO()
        결과 = SlackCliAgent().run(
            ["preflight", "--profile", "봇", "--profile-dir", str(tmp_path)], stdout=out
        )
        assert 결과 != 0



def _뼈대(state_dir: Path) -> dict[str, object]:
    return {
        "name": "봇",
        "state_dir": str(state_dir),
        "primary_engine": {"type": "claude", "binary": "/bin/echo", "model": "m"},
    }
