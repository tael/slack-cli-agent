"""Whether the MCP servers a profile declares can actually start.

Lives outside `preflight` because two callers need the same answer: the
startup gate, and the recovery report sent after a disconnect.

Reads the profile, not a config file: there is no single file to check, since
claude gets inline JSON, codex gets -c arguments, and gemini gets a file in
the work directory. Reading a path nothing writes makes the check always pass.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path

from ..config.profile import McpServerSpec
from ..core.errors import ConfigError

_SHEBANG_ENV_RE = re.compile(r"#!\s*/usr/bin/env\s+(\S+)")


def broken_mcp_servers(mcp_servers: Mapping[str, McpServerSpec]) -> list[str]:
    """Names of the declared servers that cannot start, with the reason.

    Skips the ones no engine would attach: disabled servers, and remote
    ones, which have no local executable to look at.
    """
    broken = []
    for name, spec in mcp_servers.items():
        if spec.disabled or spec.is_remote or not spec.command:
            continue
        real = shutil.which(spec.command) or spec.command
        if not os.path.exists(real):
            broken.append(f"{name} : 실행 파일 없음")
            continue
        try:
            with open(real, "rb") as f:
                first = f.readline(256).decode("utf-8", "replace").strip()
        except OSError as e:
            broken.append(f"{name} : 실행 파일을 읽지 못했습니다 : {e}")
            continue
        m = _SHEBANG_ENV_RE.match(first)
        if m and not shutil.which(m.group(1)):
            broken.append(f"{name} : {m.group(1)} 를 PATH 에서 못 찾음")
    return broken


def static_broken_mcp_servers(mcp_servers: Mapping[str, McpServerSpec]) -> list[str]:
    """Like `broken_mcp_servers`, from static facts only, without starting anything.

    Adds what a read-only run can still see: a `python -m X` server whose
    module cannot be found, and an env placeholder that does not resolve.
    Nothing is imported or executed, so this never calls subprocess.
    """
    broken = broken_mcp_servers(mcp_servers)
    already = {entry.split(" : ", 1)[0] for entry in broken}
    for name, spec in mcp_servers.items():
        if name in already or spec.disabled or spec.is_remote or not spec.command:
            continue
        module = _python_module_of(spec)
        if module and _module_found(spec.command, module) is False:
            broken.append(f"{name} : 모듈 {module} 를 찾지 못함")
            continue
        try:
            spec.resolved_env()
        except ConfigError as exc:
            broken.append(f"{name} : {exc}")
    return broken


def _python_module_of(spec: McpServerSpec) -> str:
    """The X of `python -m X`, or empty when the server is not launched that way."""
    if not os.path.basename(spec.command).startswith("python"):
        return ""
    if len(spec.args) >= 2 and spec.args[0] == "-m":
        return spec.args[1]
    return ""


def _module_found(command: str, module: str) -> bool | None:
    """Whether `module` exists for the interpreter at `command`; None when that cannot be told.

    A venv's bin/python is a symlink to the base interpreter, so the layout is
    read from the unresolved path and only the venv root is compared to ours.
    """
    launcher = Path(os.path.abspath(shutil.which(command) or command))
    root = launcher.parent.parent
    if (root / "pyvenv.cfg").is_file():
        if os.path.realpath(root) == os.path.realpath(sys.prefix):
            return _found_by_spec(module)
    elif os.path.realpath(launcher) == os.path.realpath(sys.executable):
        return _found_by_spec(module)
    roots = sorted(root.glob("lib/python*/site-packages")) + sorted(root.glob("Lib/site-packages"))
    if not roots:
        return None
    return any(_found_under(path, module.split(".")) for path in roots)


def _found_by_spec(module: str) -> bool:
    """Looks the module up on this interpreter's path without importing it or its parents."""
    parts = module.split(".")
    try:
        spec = importlib.util.find_spec(parts[0])
    except (ImportError, ValueError):
        return False
    if spec is None:
        return False
    if len(parts) == 1:
        return True
    return any(_found_under(Path(where), parts[1:]) for where in spec.submodule_search_locations or ())


def _found_under(root: Path, parts: list[str]) -> bool:
    """Whether the dotted `parts` name a package directory or a module file under `root`."""
    for part in parts[:-1]:
        root = root / part
        if not root.is_dir():
            return False
    leaf = parts[-1]
    return (root / leaf).is_dir() or any(root.glob(f"{leaf}.py")) or any(root.glob(f"{leaf}.*.so"))


def foreign_bot_mcp_paths(
    mcp_servers: Mapping[str, McpServerSpec], state_dir: os.PathLike[str] | str, home: str | None = None,
) -> list[str]:
    """MCP servers that run code out of another bot's state directory.

    One bot's tools must not depend on another bot's files, which get fixed or
    deleted without this bot knowing. A home dot-directory holding a persona/
    subdirectory counts as a bot state directory.
    """
    home_dir = os.path.realpath(home or os.path.expanduser("~"))
    own = os.path.realpath(os.path.expanduser(str(state_dir)))
    found = []
    for name, spec in mcp_servers.items():
        if spec.disabled or spec.is_remote:
            continue
        for raw in (spec.command, *spec.args):
            path = os.path.expanduser(str(raw))
            if not os.path.isabs(path):
                continue
            rel = os.path.relpath(os.path.realpath(path), home_dir)
            top = rel.split(os.sep, 1)[0]
            if rel.startswith("..") or not top.startswith("."):
                continue
            bot_dir = os.path.join(home_dir, top)
            if bot_dir != own and os.path.isdir(os.path.join(bot_dir, "persona")):
                found.append(f"{name} : 다른 봇 디렉터리 {bot_dir} 의 {path} 를 씀")
                break
    return found


def foreign_bot_skill_links(state_dir: os.PathLike[str] | str, home: str | None = None) -> list[str]:
    """Installed skills that are symlinks into another bot's state directory.

    Deleting the other bot's directory would drop these skills silently.
    """
    home_dir = os.path.realpath(home or os.path.expanduser("~"))
    own = os.path.realpath(os.path.expanduser(str(state_dir)))
    root = os.path.join(own, "skills", "installed")
    found: list[str] = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return found
    for name in names:
        link = os.path.join(root, name)
        if not os.path.islink(link):
            continue
        rel = os.path.relpath(os.path.realpath(link), home_dir)
        top = rel.split(os.sep, 1)[0]
        if rel.startswith("..") or not top.startswith("."):
            continue
        bot_dir = os.path.join(home_dir, top)
        if bot_dir != own and os.path.isdir(os.path.join(bot_dir, "persona")):
            found.append(f"skill {name} : 다른 봇 디렉터리 {bot_dir} 로 가는 링크")
    return found
