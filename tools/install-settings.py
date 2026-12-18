#!/usr/bin/env python3
"""Install the engine settings templates into a bot state directory.

    tools/install-settings.py <bot-name> [--state-dir PATH] [--engine claude]
    tools/install-settings.py <bot-name> --check   # deny differences between template and installed file
    tools/install-settings.py <bot-name> --sync    # bring installed deny entries in line with the template
    tools/install-settings.py <bot-name> --install-hook  # lay the Langfuse hook if the bot has none
    tools/install-settings.py <bot-name> --sync-hook     # overwrite a differing installed hook (backup kept)

settings files are operational artifacts and not in the repository. Without them the engine runs
with an empty fragment and no permissions.deny applies. So the templates live with the installed
code (src/slack_cli_agent/assets/engine/) and this command copies them to the state directory.

Existing files are never touched: updating the installed code must not overwrite operational files.
"""

from __future__ import annotations

import argparse
import difflib
import json
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
ASSET_DIR = REPO / "src" / "slack_cli_agent" / "assets" / "engine"
PLACEHOLDER = "__STATE__"
#: The Langfuse hook the bot code depends on (turn start time, trace id handoff). It is a copy of
#: the langfuse-observability plugin hook plus operational edits, so it ships as a non-.py asset
#: that lint and type checks skip, and lands in <state>/engine/hooks/ under its real name.
HOOK_ASSET_NAME = "langfuse_hook.py.asset"
HOOK_NAME = "langfuse_hook.py"

sys.path.insert(0, str(REPO / "src"))

from slack_cli_agent.engine.claude_settings import load_settings_file  # noqa: E402

#: Template file names: the common file, per-trust-level overlays (general, trusted, owner),
#: and the operator_full channel overlay. owner, trusted and operator_full are empty fragments
#: or only block credentials, so they leave the common file's Bash/Edit/Write non-blocking;
#: blanket tool blocking exists only in general.
#: engine/claude.py `_settings_value` picks operator_full instead of general only for a GENERAL
#: request whose tool names already include Bash/Edit/Write/NotebookEdit (auth/policy.py
#: `channel_tools_for` yields those only for a channel with the operator_full flag, so both
#: axes hang on one flag).
ASSET_NAMES = (
    "settings-claude.json",
    "settings-claude.general.json",
    "settings-claude.trusted.json",
    "settings-claude.owner.json",
    "settings-claude.operator_full.json",
)


def permission_path(state_dir: Path, home: Path) -> str:
    """Path notation used by claude permission rules: `~` under home, `//` absolute outside it.

    Both sides get resolved first: a relative state dir would otherwise never
    match home and get written as a bogus //relative/path rule.
    """
    resolved = state_dir.expanduser().resolve()
    home = home.expanduser().resolve()
    try:
        relative = resolved.relative_to(home)
    except ValueError:
        return "//" + str(resolved).lstrip("/")
    return "~/" + relative.as_posix()


def substitute(node: Any, value: str) -> Any:
    if isinstance(node, str):
        return node.replace(PLACEHOLDER, value)
    if isinstance(node, list):
        return [substitute(item, value) for item in node]
    if isinstance(node, dict):
        return {substitute(key, value): substitute(item, value) for key, item in node.items()}
    return node


def render(source: Path, state_dir: Path, home: Path) -> str:
    """Substitution happens on parsed values, not on the raw text: a state
    path holding a quote, a backslash or a newline breaks the JSON otherwise."""
    document = json.loads(source.read_text(encoding="utf-8"))
    rendered = substitute(document, permission_path(state_dir, home))
    return json.dumps(rendered, ensure_ascii=False, indent=2) + "\n"


def install(
    state_dir: Path,
    engine: str = "claude",
    home: Path | None = None,
    asset_dir: Path | None = None,
) -> tuple[list[Path], list[Path]]:
    """Files created and files skipped because they already exist."""
    if engine != "claude":
        raise SystemExit(f"{engine} 엔진에는 settings 본보기가 없다")
    home = home or Path.home()
    asset_dir = asset_dir or ASSET_DIR
    target_dir = state_dir / "engine"
    target_dir.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []
    skipped: list[Path] = []
    for name in ASSET_NAMES:
        target = target_dir / name
        if target.exists():
            skipped.append(target)
            continue
        target.write_text(render(asset_dir / name, state_dir, home), encoding="utf-8")
        # Shape check on what was actually written, not on the asset: a bad
        # substitution would otherwise only show up as a dead deny list.
        load_settings_file(target)
        created.append(target)
    return created, skipped


def hook_paths(state_dir: Path, asset_dir: Path | None = None) -> tuple[Path, Path]:
    """Bundled hook asset and where it lives in the state directory."""
    asset = (asset_dir or ASSET_DIR) / "hooks" / HOOK_ASSET_NAME
    return asset, state_dir / "engine" / "hooks" / HOOK_NAME


def install_hook(state_dir: Path, asset_dir: Path | None = None) -> list[Path]:
    """Lay the hook only where none exists; an installed file is left as it is."""
    asset, target = hook_paths(state_dir, asset_dir)
    if target.exists():
        return []
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(asset.read_bytes())
    return [target]


def _line_difference(asset: Path, target: Path) -> str:
    """Added and removed line counts of the installed file against the bundled one."""
    old = target.read_text(encoding="utf-8", errors="replace").splitlines()
    new = asset.read_text(encoding="utf-8").splitlines()
    added = removed = 0
    for line in difflib.unified_diff(old, new, lineterm="", n=0):
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return f"설치본에 없는 줄 {added}, 설치본에만 있는 줄 {removed}"


def check_hook(state_dir: Path, asset_dir: Path | None = None) -> list[str]:
    """A bot without the hook is not reported; an installed hook that differs from the asset is."""
    asset, target = hook_paths(state_dir, asset_dir)
    if not target.exists() or target.read_bytes() == asset.read_bytes():
        return []
    return [f"{target} : 훅이 본보기와 다름 ({_line_difference(asset, target)})"]


def _unused_backup(target: Path) -> Path:
    """First `<name>.bak-sync[.N]` beside target that does not exist, so an earlier backup is never overwritten."""
    backup = target.with_name(target.name + ".bak-sync")
    number = 1
    while backup.exists():
        number += 1
        backup = target.with_name(f"{target.name}.bak-sync.{number}")
    return backup


def sync_hook(state_dir: Path, asset_dir: Path | None = None) -> list[str]:
    """Overwrite a differing installed hook with the asset after keeping a backup; sync() never does this."""
    problems = check_hook(state_dir, asset_dir)
    if not problems:
        return []
    asset, target = hook_paths(state_dir, asset_dir)
    backup = _unused_backup(target)
    backup.write_bytes(target.read_bytes())
    target.write_bytes(asset.read_bytes())
    return [f"{target} : 훅을 본보기로 덮었다. 이전 파일은 {backup}"]


#: deny entries removed from the template. install() skips installed files, so editing the
#: template never reaches running bots, and an entry only in the installed file cannot be told
#: apart from one the organization added. So removed entries are listed here and check() reports
#: the ones still left in installed files. Add to this table whenever a deny is removed from
#: the template. Entries may use __STATE__; check() and sync() substitute it as for the template
#: before comparing.
RETIRED: dict[str, dict[str, str]] = {
    "settings-claude.json": {
        "Read(~/.claude/**)": "2026-11-09 c6f8355f 소유자 밖 수준 덧씌움으로 옮김",
        "Read(__STATE__/engine/**)": (
            "2026-12-01 봇이 자기 settings·hooks 를 못 읽어 비밀값 파일만 막는 쪽으로 좁힘"
        ),
    },
}


def retired_for(name: str, state_dir: Path, home: Path, retired: dict[str, dict[str, str]]) -> dict[str, str]:
    """The removed-entry table with `__STATE__` replaced by the installed notation."""
    value = permission_path(state_dir, home)
    return {substitute(entry, value): reason for entry, reason in retired.get(name, {}).items()}


def _covered(entry: str, installed: list[str]) -> bool:
    """True if an installed entry already covers it, e.g. `Read(~/.config/**)` covers `Read(~/.config/gh/**)`."""
    if entry in installed:
        return True
    if "(" not in entry or not entry.endswith(")"):
        return False
    tool, _, pattern = entry[:-1].partition("(")
    for other in installed:
        if not other.startswith(tool + "(") or not other.endswith("/**)"):
            continue
        prefix = other[len(tool) + 1:-len("**)")]
        if pattern.startswith(prefix):
            return True
    return False


def check(
    state_dir: Path,
    home: Path | None = None,
    asset_dir: Path | None = None,
    retired: dict[str, dict[str, str]] | None = None,
) -> list[str]:
    """Deny differences between installed settings and the current template; empty means in sync.

    Reported: files and deny entries in the template but not installed, and entries removed from
    the template but still installed. Other installed-only entries were added by the organization
    and are not reported.
    """
    home = home or Path.home()
    asset_dir = asset_dir or ASSET_DIR
    retired = RETIRED if retired is None else retired
    problems: list[str] = []
    for name in ASSET_NAMES:
        target = state_dir / "engine" / name
        if not target.exists():
            problems.append(f"{target} : 파일 없음")
            continue
        expected = json.loads(render(asset_dir / name, state_dir, home))
        installed = (load_settings_file(target).get("permissions") or {}).get("deny") or []
        for entry in (expected.get("permissions") or {}).get("deny") or []:
            if not _covered(entry, installed):
                problems.append(f"{target} : 본보기에 있는데 없음 {entry}")
        for entry, reason in retired_for(name, state_dir, home, retired).items():
            if entry in installed:
                problems.append(f"{target} : 본보기에서 뺀 항목이 남음 {entry} ({reason})")
    problems.extend(check_hook(state_dir, asset_dir))
    return problems


def sync(
    state_dir: Path,
    home: Path | None = None,
    asset_dir: Path | None = None,
    retired: dict[str, dict[str, str]] | None = None,
) -> list[str]:
    """Bring installed deny entries in line with the template; returns the changes, one per line.

    install() skips existing files, so template edits never reach running bots; this fills that
    gap. It does two things only: remove entries listed in RETIRED, and add entries in the
    template but not installed. Other installed-only entries were added by the organization and
    stay. It never writes an empty deny list.
    """
    home = home or Path.home()
    asset_dir = asset_dir or ASSET_DIR
    retired = RETIRED if retired is None else retired
    changes: list[str] = []
    for name in ASSET_NAMES:
        target = state_dir / "engine" / name
        if not target.exists():
            continue
        document = json.loads(target.read_text(encoding="utf-8"))
        permissions = document.get("permissions")
        if not isinstance(permissions, dict) or not isinstance(permissions.get("deny"), list):
            continue
        deny: list[str] = list(permissions["deny"])
        before = list(deny)
        for entry in retired_for(name, state_dir, home, retired):
            while entry in deny:
                deny.remove(entry)
                changes.append(f"{target} : 뺐다 {entry}")
        expected = json.loads(render(asset_dir / name, state_dir, home))
        for entry in (expected.get("permissions") or {}).get("deny") or []:
            if not _covered(entry, deny):
                deny.append(entry)
                changes.append(f"{target} : 더했다 {entry}")
        if deny == before:
            continue
        if not deny:
            raise SystemExit(f"{target} : deny 가 비게 되는 수정이라 멈춘다")
        backup = target.with_name(target.name + ".bak-sync")
        backup.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
        permissions["deny"] = deny
        target.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        load_settings_file(target)
    return changes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="엔진 settings 본보기를 상태 디렉터리에 깐다")
    parser.add_argument("name", help="봇 이름")
    parser.add_argument("--state-dir", default=None, help="상태 디렉터리. 기본은 ~/.<봇이름>")
    parser.add_argument("--engine", default="claude", help="엔진 종류. 지금은 claude 뿐")
    parser.add_argument(
        "--check", action="store_true",
        help="깔지 않고 본보기와 운영물의 deny 차이만 출력한다. 차이가 있으면 종료코드 1",
    )
    parser.add_argument(
        "--sync", action="store_true",
        help="운영물의 deny 를 지금 본보기에 맞춘다. 뺀 항목을 지우고 빠진 항목을 더한다",
    )
    parser.add_argument(
        "--install-hook", action="store_true",
        help="Langfuse 훅이 없는 봇에 훅을 깐다. 이미 있으면 건드리지 않는다",
    )
    parser.add_argument(
        "--sync-hook", action="store_true",
        help="운영 훅이 본보기와 다르면 백업을 남기고 본보기로 덮는다. --sync 는 훅을 건드리지 않는다",
    )
    args = parser.parse_args(argv)
    state_dir = (
        Path(args.state_dir).expanduser() if args.state_dir else Path.home() / f".{args.name}"
    )
    if args.install_hook or args.sync_hook:
        lines = [f"깔았다 : {path}" for path in install_hook(state_dir)] if args.install_hook else []
        lines += sync_hook(state_dir) if args.sync_hook else []
        for line in lines:
            print(line)
        if not lines:
            print(f"고칠 것 없음 : {state_dir / 'engine' / 'hooks'}")
        return 0
    if args.sync:
        changes = sync(state_dir)
        for line in changes:
            print(line)
        if not changes:
            print(f"고칠 것 없음 : {state_dir / 'engine'}")
        return 0
    if args.check:
        problems = check(state_dir)
        for line in problems:
            print(line)
        if not problems:
            print(f"어긋남 없음 : {state_dir / 'engine'}")
        return 1 if problems else 0
    created, skipped = install(state_dir, args.engine)
    for path in created:
        print(f"만들었다 : {path}")
    for path in skipped:
        print(f"이미 있어 건너뛴다 : {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
