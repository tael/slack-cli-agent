"""Which secret store this host has, and the Linux operations on it.

macOS keeps using `/usr/bin/security` (called from its own callers). Linux uses
`secret-tool` (libsecret) or the `secretstorage` package, whichever is
installed. With neither, callers refuse before posting a button.
"""

from __future__ import annotations

import importlib
import shutil
import subprocess
import sys
from typing import Any

from ..core.errors import ConfigError

SECURITY_BIN = "/usr/bin/security"
_TIMEOUT_SEC = 15


class KeychainUnavailable(ConfigError):
    """No usable secret store on this host."""


def backend_kind() -> str | None:
    """One of "security", "secret-tool", "secretstorage", or None."""
    if sys.platform == "darwin":
        return "security"
    if not sys.platform.startswith("linux"):
        return None
    if shutil.which("secret-tool"):
        return "secret-tool"
    try:
        importlib.import_module("secretstorage")
    except ImportError:
        return None
    return "secretstorage"


def require_backend() -> str:
    kind = backend_kind()
    if kind is None:
        raise KeychainUnavailable(
            "이 호스트에는 키체인 백엔드가 없다. 리눅스는 secret-tool(libsecret-tools) 또는 "
            "secretstorage 패키지를 설치해야 보안 입력을 쓸 수 있다"
        )
    return kind


def _attrs(service: str, account: str) -> dict[str, str]:
    return {"service": service, "account": account}


def _tool_args(service: str, account: str) -> list[str]:
    return ["service", service, "account", account]


def _collection() -> Any:
    ss = importlib.import_module("secretstorage")
    collection = ss.get_default_collection(ss.dbus_init())
    if collection.is_locked():
        collection.unlock()
    return collection


def _run_tool(args: list[str], value: str | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["secret-tool", *args], input=value, capture_output=True, text=True,
            timeout=_TIMEOUT_SEC, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("secret-tool 실행 실패") from exc


def linux_store(service: str, account: str, value: str) -> None:
    kind = require_backend()
    if kind == "secret-tool":
        # The value goes on stdin so it never appears in an argument list.
        done = _run_tool(["store", f"--label={service}", *_tool_args(service, account)], value)
        if done.returncode != 0:
            raise RuntimeError("키체인 저장 실패")
        return
    try:
        _collection().create_item(
            service, _attrs(service, account), value.encode("utf-8"), replace=True
        )
    except (OSError, RuntimeError, LookupError) as exc:
        raise RuntimeError("키체인 저장 실패") from exc


def linux_lookup(service: str, account: str) -> str:
    """Stored value, or raises RuntimeError when absent or unreadable."""
    kind = require_backend()
    if kind == "secret-tool":
        done = _run_tool(["lookup", *_tool_args(service, account)])
        if done.returncode != 0 or not done.stdout:
            raise RuntimeError("키체인 항목을 읽지 못했다")
        return done.stdout.rstrip("\n")
    try:
        items = list(_collection().search_items(_attrs(service, account)))
        if not items:
            raise RuntimeError("키체인 항목을 읽지 못했다")
        return bytes(items[0].get_secret()).decode("utf-8")
    except (OSError, LookupError) as exc:
        raise RuntimeError("키체인 항목을 읽지 못했다") from exc


def linux_delete(service: str, account: str) -> None:
    kind = require_backend()
    if kind == "secret-tool":
        if _run_tool(["clear", *_tool_args(service, account)]).returncode != 0:
            raise RuntimeError("키체인 항목을 삭제하지 못했다")
        return
    try:
        for item in _collection().search_items(_attrs(service, account)):
            item.delete()
    except (OSError, LookupError) as exc:
        raise RuntimeError("키체인 항목을 삭제하지 못했다") from exc
