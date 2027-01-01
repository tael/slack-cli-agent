"""Preflight checks that the code the bot will run imports, compiles and matches origin."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar

from .check import CheckResult, PreflightCheck, PreflightContext


def _undefined_name_lines(tree: ast.AST) -> dict[str, int]:
    """Names referenced (``Load``) that nothing in the module ever defines.

    A plain compile only catches a bad name once execution reaches that line;
    this catches it before the process starts.
    """
    import builtins as _builtins

    defined = set(dir(_builtins)) | {"__file__", "__name__", "__doc__", "__spec__"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
            args = getattr(node, "args", None)
            if args is not None:
                defined.update(a.arg for a in getattr(args, "args", []))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            defined.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                defined.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.arg):
            defined.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            defined.add(node.name)
        elif isinstance(node, ast.comprehension):
            for inner in ast.walk(node.target):
                if isinstance(inner, ast.Name):
                    defined.add(inner.id)

    missing: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in defined:
            missing.setdefault(node.id, node.lineno)
    return missing


#: Modules the long-running commands import only after the gate has passed.
#: `cli._default_application` pulls in `core.application` lazily. That module
#: does not import the Slack SDK at module level: `Application.from_profile`
#: imports `slack_sdk.WebClient` and the ingress connector imports
#: `slack_sdk.socket_mode` inside the call, so both are listed explicitly.
#: `claude_agent_sdk` is imported by the first claude call.
CORE_BOOT_MODULES: tuple[str, ...] = (
    "slack_cli_agent.core.application",
    "slack_sdk",
    "slack_sdk.socket_mode",
    "slack_sdk.socket_mode.response",
    "claude_agent_sdk",
)


class CoreImportCheck(PreflightCheck):
    """Imports the core modules boot needs, before boot.

    worker and ingress import `core.application` only after the suite reports
    boot-ready. A broken core (a syntax error, a missing dependency, an
    exception at module level) would otherwise pass every check and then die
    with an ImportError, which launchd answers with a restart. Restarting does
    not fix a broken install, so the failure has to surface here, where a
    fatal result becomes EX_CONFIG and run.sh leaves a block marker.
    """

    name: ClassVar[str] = "core_import"

    def __init__(self, modules: Sequence[str] = CORE_BOOT_MODULES) -> None:
        self._modules = tuple(modules)

    def run(self, ctx: PreflightContext) -> CheckResult:
        bad: list[str] = []
        for module in self._modules:
            try:
                importlib.import_module(module)
            except Exception as exc:  # noqa: BLE001 - any module-level failure blocks boot
                bad.append(f"{module} : {exc!r}")
        if bad:
            return CheckResult(ok=False, detail="코어 모듈 import 실패 - " + "; ".join(bad))
        return CheckResult(ok=True, detail="코어 모듈 import 점검 통과")


def _package_source_root() -> Path | None:
    """The directory this package was imported from, or None.

    For an editable install this is `src/slack_cli_agent` inside the working
    tree; for a wheel install it is site-packages, which is not a git tree and
    makes SourceTreeCheck pass. Tests replace this to keep the suite offline.
    """
    return Path(__file__).resolve().parents[1]


class SourceTreeCheck(PreflightCheck):
    """Warns when the tree the bot runs from has drifted from origin/main.

    An editable install runs whatever is checked out. A branch switched in the
    operational tree, or an uncommitted edit left there, reaches the next boot
    without review. The check fetches origin, then asks two things: is HEAD an
    ancestor of origin/main (being behind is fine, local commits are not), and
    is the tree clean, untracked files included. Every finding is a warning:
    the point is to make the drift visible at boot, not to keep the bot down,
    and a failed fetch says nothing about the tree itself.
    """

    name: ClassVar[str] = "source_tree"

    def __init__(
        self,
        root: Path | None = None,
        *,
        remote: str = "origin",
        branch: str = "main",
        timeout: float = 15.0,
    ) -> None:
        self._root = root
        self._remote = remote
        self._branch = branch
        self._timeout = timeout

    def _git(self, top: Path, *args: str, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "--no-optional-locks", "-C", str(top), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )

    def run(self, ctx: PreflightContext) -> CheckResult:
        root = self._root if self._root is not None else _package_source_root()
        if root is None or shutil.which("git") is None:
            return CheckResult(ok=True, detail="git 작업 트리가 아니라 점검하지 않는다")
        try:
            found = self._git(root, "rev-parse", "--show-toplevel")
        except (OSError, subprocess.TimeoutExpired):
            return CheckResult(ok=True, detail="git 작업 트리가 아니라 점검하지 않는다")
        if found.returncode != 0:
            return CheckResult(ok=True, detail="git 작업 트리가 아니라 점검하지 않는다")
        top = Path(found.stdout.strip())
        target = f"{self._remote}/{self._branch}"
        problems: list[str] = []

        try:
            fetched = self._git(top, "fetch", "--quiet", self._remote, self._branch, timeout=self._timeout)
            fetch_error = None if fetched.returncode == 0 else (fetched.stderr or fetched.stdout).strip()
        except subprocess.TimeoutExpired:
            fetch_error = f"{self._timeout:g}초 안에 끝나지 않았다"
        except OSError as exc:
            fetch_error = str(exc)
        if fetch_error is not None:
            last = fetch_error.splitlines()[-1][:200] if fetch_error else "원인 미상"
            problems.append(f"원격 조회 실패, 로컬 {target} 기준으로 판정했다 ({last})")

        try:
            ancestor = self._git(top, "merge-base", "--is-ancestor", "HEAD", f"refs/remotes/{target}")
            status = self._git(top, "status", "--porcelain")
        except (OSError, subprocess.TimeoutExpired) as exc:
            problems.append(f"git 상태를 읽지 못했다 : {exc}")
            return CheckResult(ok=False, detail=f"{top} : " + "; ".join(problems), fatal=False)

        if ancestor.returncode == 1:
            head = self._git(top, "rev-parse", "--short", "HEAD").stdout.strip()
            problems.append(f"HEAD {head} 가 {target} 의 조상이 아니다")
        elif ancestor.returncode != 0:
            problems.append(f"{target} 와 비교하지 못했다 : {ancestor.stderr.strip()[:200]}")
        if status.returncode != 0:
            problems.append(f"작업 트리 상태를 읽지 못했다 : {status.stderr.strip()[:200]}")
        else:
            dirty = [line[3:] for line in status.stdout.splitlines() if line.strip()]
            if dirty:
                shown = ", ".join(dirty[:5]) + (f" 외 {len(dirty) - 5}건" if len(dirty) > 5 else "")
                problems.append(f"커밋하지 않은 변경 {len(dirty)}건 : {shown}")

        if problems:
            return CheckResult(ok=False, detail=f"{top} : " + "; ".join(problems), fatal=False)
        return CheckResult(ok=True, detail=f"{top} : HEAD 가 {target} 의 조상이고 작업 트리가 깨끗하다")


class CompileCheck(PreflightCheck):
    """`py_compile`s every configured plugin module before boot.

    This sits deliberately *before* `PluginAstCheck` in the suite: an
    `ast.parse` of broken source raises `SyntaxError`, and PluginAstCheck
    treats that as "can't read, not my job" and passes (its concern is
    undefined names, not whether the file compiles). So without this check a
    plugin that does not even parse sails through preflight and blows up at
    import — long after boot has reported boot-ready.

    Degrades to a pass when a module can't be found or its source can't be
    read, for the same reason PluginAstCheck does: locating and loading the
    module is `PluginLoader`'s job and must not be reported twice. A syntax
    error, by contrast, is exactly what this check exists to catch.
    """

    name: ClassVar[str] = "plugin_compile"

    def run(self, ctx: PreflightContext) -> CheckResult:
        if not ctx.profile.plugins:
            return CheckResult(ok=True, detail="컴파일할 플러그인이 없다")
        bad: list[str] = []
        for entry in ctx.profile.plugins:
            module_path = entry.partition(":")[0]
            try:
                spec = importlib.util.find_spec(module_path)
            except (ImportError, ValueError, ModuleNotFoundError, AttributeError):
                continue
            if spec is None or not spec.origin or not spec.origin.endswith(".py"):
                continue
            try:
                source = Path(spec.origin).read_text(encoding="utf-8")
            except OSError:
                continue
            try:
                compile(source, spec.origin, "exec")
            except SyntaxError as exc:
                where = f"{exc.lineno}행" if exc.lineno else "위치 미상"
                bad.append(f"{module_path} : 구문 오류 - {exc.msg} ({where})")
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad))
        return CheckResult(ok=True, detail="플러그인 컴파일 점검 통과")


class PluginAstCheck(PreflightCheck):
    """Checks every configured plugin module for a Load of a name nothing defines.

    A syntax error is caught at compile time; an undefined name is not — it
    passes `python -m py_compile` and blows up the first time the branch that
    references it actually runs, which may be long after boot. Each
    `profile.plugins` entry is scanned in turn.

    Degrades to a pass when a module can't be found or its source can't be
    read: locating the module is `PluginLoader`'s job, and this check must
    not duplicate that failure under a different name.
    """

    name: ClassVar[str] = "plugin_ast_names"

    def run(self, ctx: PreflightContext) -> CheckResult:
        if not ctx.profile.plugins:
            return CheckResult(ok=True, detail="점검할 플러그인이 없다")
        bad: list[str] = []
        for entry in ctx.profile.plugins:
            module_path = entry.partition(":")[0]
            try:
                spec = importlib.util.find_spec(module_path)
            except (ImportError, ValueError, ModuleNotFoundError, AttributeError):
                continue
            if spec is None or not spec.origin or not spec.origin.endswith(".py"):
                continue
            try:
                source = Path(spec.origin).read_text(encoding="utf-8")
                tree = ast.parse(source, filename=spec.origin)
            except (OSError, SyntaxError):
                continue
            missing = _undefined_name_lines(tree)
            if missing:
                detail = ", ".join(
                    f"{name} ({lineno}행)"
                    for name, lineno in sorted(missing.items(), key=lambda kv: kv[1])
                )
                bad.append(f"{module_path} : 정의되지 않은 이름 참조 - {detail}")
        if bad:
            return CheckResult(ok=False, detail="; ".join(bad))
        return CheckResult(ok=True, detail="플러그인 이름 참조 점검 통과")


