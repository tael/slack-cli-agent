from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*$")

_SECRET_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{20,}"),
)


class RegistryError(ValueError):
    """Reason a single entry is rejected; the message is shown to the user as is."""


@dataclass(frozen=True)
class Rejection:
    """A rejected entry; name is the directory name."""

    name: str
    path: Path
    reason: str


def reject_secret(text: str) -> None:
    if any(p.search(text) for p in _SECRET_PATTERNS):
        raise RegistryError("비밀값으로 보이는 문자열이 있다. 환경변수나 키체인으로 옮긴다")


def check_name(name: str, dir_name: str, label: str) -> None:
    if not NAME_RE.match(name):
        raise RegistryError(f"{label} 형식 오류: {name!r} (소문자 영숫자와 - _ 만)")
    if name != dir_name:
        raise RegistryError(f"{label} {name!r} 가 디렉터리 이름 {dir_name!r} 와 다르다")


def require_text(meta: Mapping[str, object], key: str, *, required: bool = True) -> str:
    if key not in meta or meta[key] == "":
        if required:
            raise RegistryError(f"{key} 가 필요하다")
        return ""
    value = meta[key]
    if not isinstance(value, str):
        raise RegistryError(f"{key} 는 문자열이어야 한다")
    return value


def optional_bool(meta: Mapping[str, object], key: str, default: bool) -> bool:
    if key not in meta:
        return default
    value = meta[key]
    if value not in ("true", "false"):
        raise RegistryError(f"{key} 는 true 나 false 여야 한다: {value!r}")
    return value == "true"


def require_list(meta: Mapping[str, object], key: str) -> tuple[str, ...]:
    if key not in meta:
        raise RegistryError(f"{key} 가 필요하다")
    value = meta[key]
    if not isinstance(value, list):
        raise RegistryError(f"{key} 는 [a, b] 형태의 목록이어야 한다")
    return tuple(value)


def check_keys(meta: Mapping[str, object], allowed: frozenset[str]) -> None:
    extra = sorted(set(meta) - allowed)
    if extra:
        raise RegistryError(f"알 수 없는 키: {', '.join(extra)} (오타면 조용히 무시되므로 거부한다)")


def check_capability_names(names: tuple[str, ...]) -> None:
    for name in names:
        if not CAPABILITY_RE.match(name):
            raise RegistryError(f"능력 이름 형식 오류: {name!r} (소문자.점.밑줄만)")


T = TypeVar("T")


def scan_directory(
    root: Path, filename: str, parse: Callable[[str, str, Path], T]
) -> tuple[list[T], list[Rejection], str]:
    """Parse filename in each entry directory under root.

    Returns (loaded entries, rejections, global error). The global error is set only when root itself is
    unreadable, and then the rest are empty. One bad entry rejects only that entry.
    Dot-prefixed names and non-directories are skipped.
    """
    try:
        entries = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError as exc:
        return [], [], f"{root} 를 읽지 못했다: {exc.strerror or exc}"
    items: list[T] = []
    rejected: list[Rejection] = []
    for directory in entries:
        path = directory / filename
        try:
            if not path.is_file():
                raise RegistryError(f"{filename} 가 없다")
            text = path.read_text(encoding="utf-8")
            items.append(parse(text, directory.name, path))
        except RegistryError as exc:
            rejected.append(Rejection(directory.name, path, str(exc)))
        except (OSError, UnicodeDecodeError) as exc:
            rejected.append(Rejection(directory.name, path, f"파일을 읽지 못했다: {exc}"))
    return items, rejected, ""
