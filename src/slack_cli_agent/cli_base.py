"""Contract every subcommand of the single entry point CLI shares, and the --profile handling most of them use."""

from __future__ import annotations

import argparse
import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import ClassVar, TextIO

from .config.operator_mcp import inherit_operator_mcp
from .config.paths import default_profile_dirs
from .config.profile import Profile
from .engine.claude_sdk import SDK_OPTION
from .guard.claude_call import export_sdk_calls


class CliCommand(ABC):
    name: ClassVar[str]
    help: ClassVar[str] = ""

    @abstractmethod
    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        pass

    @abstractmethod
    def execute(self, args: argparse.Namespace, stdout: TextIO) -> int:
        pass


def _search_dirs(given: list[str] | None) -> list[Path]:
    """One resolution for every command that takes --profile-dir."""
    if given:
        return [Path(p).expanduser() for p in given]
    return list(default_profile_dirs())


class ProfileAwareCommand(CliCommand):
    """Shared `--profile`/`--profile-dir` handling.

    Handled once here so concrete commands only ever deal with an
    already-loaded `Profile`.
    """

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--profile", required=True, help="프로필 이름")
        parser.add_argument(
            "--profile-dir",
            action="append",
            default=None,
            help=(
                "프로필 파일(<이름>.json)을 찾을 디렉터리. 여러 번 줄 수 있다. "
                "기본은 $SLACK_CLI_AGENT_PROFILE_DIR, 사용자 설정 디렉터리, 현재 디렉터리 순"
            ),
        )
        self.add_command_arguments(parser)

    @abstractmethod
    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Command-specific arguments; leave the body empty if there are none."""

    def execute(self, args: argparse.Namespace, stdout: TextIO) -> int:
        search_dirs = _search_dirs(args.profile_dir)
        profile = inherit_operator_mcp(Profile.load(args.profile, search_dirs))
        export_sdk_calls(profile.primary_engine.options.get(SDK_OPTION) is True, os.environ)
        return self.execute_with_profile(profile, args, stdout)

    @abstractmethod
    def execute_with_profile(
        self, profile: Profile, args: argparse.Namespace, stdout: TextIO
    ) -> int:
        pass
