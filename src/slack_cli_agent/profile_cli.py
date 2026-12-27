"""`profile` subcommand: read and change one profile's non-secret engine options."""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path
from typing import TextIO

from .cli_base import CliCommand
from .config.paths import default_profile_dirs
from .config.profile import Profile
from .config.profile_edit import (
    KeyRejected,
    backup_file,
    get_value,
    load_data,
    locate_profile,
    parse_value,
    render,
    restore,
    set_value,
    summary,
)
from .config.settings_view import read_setting, readable_name
from .core.errors import ConfigError
from .core.owner_turn import profile_edit_refusal
from .core.secrets import redact
from .core.timezones import KST
from .reliability.bootrecord import read_boot_record

RESTART_NOTICE = (
    "반영 시점 : 프로필은 봇이 기동할 때 한 번 읽는다. 이 명령은 봇을 재기동하지 않으므로"
    " 봇을 재기동하기 전까지 다음 턴도 이전 값으로 동작한다"
)

#: The processes that read the profile when they start.
_BOOT_ROLES = ("worker", "ingress")


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, KST).strftime("%Y-%m-%d %H:%M:%S KST")


def _setting_report(path: Path, name: str) -> list[str]:
    found = read_setting(path, name)
    saved = path.stat().st_mtime
    paths = Profile.from_dict(load_data(path)).paths
    records = {role: read_boot_record(paths.boot_record(role)) for role in _BOOT_ROLES}
    lines = [
        render(found.value),
        f"출처 : {'프로필' if found.from_profile else '기본값'}",
        f"프로필 파일 수정 시각 : {_stamp(saved)}",
    ]
    lines += [
        f"{role} 기동 시각 : {_stamp(record.started_at) if record else '기록 없음'}"
        for role, record in records.items()
    ]
    if any(record and record.started_at < saved for record in records.values()):
        verdict = "파일이 기동 뒤에 바뀌었다. 재기동 전까지 떠 있는 프로세스가 이 값을 쓴다고 말할 수 없다"
    elif all(records.values()):
        verdict = "파일이 기동 전에 저장됐다. 떠 있는 프로세스가 기동 때 이 파일을 읽었다"
    else:
        verdict = "기동 기록이 없는 프로세스가 있어 반영 여부는 확인 못 함"
    return [*lines, f"반영 : {verdict}"]


class ProfileCommand(CliCommand):
    """Read and change the non-secret engine options of one profile.

    Owner gate: inside an engine turn the command runs only when the worker
    marked the turn as the owner's or a listed bot's (core/owner_turn.py), and the pretool guard
    refuses the command text on any other turn. A person at a terminal has no
    turn markers and is allowed.
    """

    name = "profile"
    help = "프로필의 비밀 아닌 엔진 옵션을 읽고 바꾼다"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        sub = parser.add_subparsers(dest="action", required=True)
        for action, text in (("get", "값을 읽는다"), ("set", "값을 바꾼다"), ("restore", "백업으로 되돌린다")):
            one = sub.add_parser(action, help=text)
            one.add_argument("--profile", "--bot", dest="profile", required=True, help="프로필 이름")
            one.add_argument(
                "--profile-dir", action="append", default=None,
                help="프로필 파일(<이름>.json)을 찾을 디렉터리. 기본은 run.sh 와 같은 탐색 순서",
            )
            if action == "get":
                one.add_argument("key", nargs="?", default=None, help="점 경로. 생략하면 허용 키 요약")
            elif action == "set":
                one.add_argument("key", help="점 경로. 예: primary_engine.options.accounts")
                one.add_argument("value", help="JSON 값")
                one.add_argument("--dry-run", action="store_true", help="검증과 변경 전후만 보이고 쓰지 않는다")
            else:
                one.add_argument("--backup", required=True, help="백업 파일명(같은 디렉터리의 이름만)")

    def execute(self, args: argparse.Namespace, stdout: TextIO) -> int:
        if not (args.action == "get" and args.key is not None):
            refusal = profile_edit_refusal(os.environ)
            if refusal:
                print(f"거부 : {refusal}", file=stdout)
                return 2
        try:
            path = locate_profile(args.profile, self._search_dirs(args.profile_dir))
            return self._run(args, path, stdout)
        except KeyRejected as exc:
            print(f"거부된 키 : {exc.key}", file=stdout)
            return 2
        except ConfigError as exc:
            print(f"오류 : {exc}", file=stdout)
            return 1

    @staticmethod
    def _search_dirs(given: list[str] | None) -> list[Path]:
        return [Path(p).expanduser() for p in given] if given else list(default_profile_dirs())

    def _run(self, args: argparse.Namespace, path: Path, stdout: TextIO) -> int:
        if args.action == "get":
            if args.key is None:
                print(redact(json.dumps(summary(path), ensure_ascii=False, indent=2)), file=stdout)
            elif name := readable_name(args.key):
                print("\n".join(_setting_report(path, name)), file=stdout)
            else:
                print(render(get_value(path, args.key)), file=stdout)
            return 0
        if args.action == "restore":
            backup_file(path, args.backup)
            done = restore(path, args.backup)
            print(f"복원 : {args.backup}", file=stdout)
            print(f"복원 직전 백업 : {done.backup}", file=stdout)
            print(RESTART_NOTICE, file=stdout)
            return 0
        parse_value(args.value)
        result = set_value(path, args.key, args.value, dry_run=args.dry_run)
        print(f"키 : {result.key}", file=stdout)
        print(f"변경 전 : {render(result.before)}", file=stdout)
        print(f"변경 후 : {render(result.after)}", file=stdout)
        if result.wrote:
            print(f"백업 : {result.backup}", file=stdout)
            print(RESTART_NOTICE, file=stdout)
        else:
            print("--dry-run : 검증만 했고 파일은 그대로다", file=stdout)
        return 0
