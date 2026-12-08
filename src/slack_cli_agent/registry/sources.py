"""Source registry: loader and validator for `sources/<name>/SOURCE.md`.

Frontmatter fields

    name          must equal the directory name     description   what is there and when to look     access        CLI
command, path, or `builtin:<tool,...>` (engine built-in tools)     kind          read | write | send     capabilities
capability names (e.g. web.search, local.files)     enabled       true | false (default true)     health        short
check command (default: the access path or executable exists)

A bad entry is rejected alone and its reason goes to `SourceLoad.rejected`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .common import (
    RegistryError,
    Rejection,
    check_capability_names,
    check_keys,
    check_name,
    optional_bool,
    reject_secret,
    require_list,
    require_text,
    scan_directory,
)
from .frontmatter import parse_document

SOURCE_FILE = "SOURCE.md"
KINDS = ("read", "write", "send")
_KEYS = frozenset({"name", "description", "access", "kind", "capabilities", "enabled", "health"})


class SourceError(RegistryError):
    pass


@dataclass(frozen=True)
class Source:
    name: str
    description: str
    access: str
    kind: str
    capabilities: tuple[str, ...]
    enabled: bool
    health: str
    path: Path


@dataclass(frozen=True)
class SourceLoad:
    sources: tuple[Source, ...]
    rejected: tuple[Rejection, ...]
    #: Non-empty means the whole registry could not be read (root directory error).
    error: str = ""


def parse_source(text: str, dir_name: str, path: Path) -> Source:
    try:
        reject_secret(text)
        meta, _ = parse_document(text)
        check_keys(meta, _KEYS)
        name = require_text(meta, "name")
        check_name(name, dir_name, "name")
        kind = require_text(meta, "kind")
        if kind not in KINDS:
            raise SourceError(f"kind 는 {'|'.join(KINDS)} 중 하나여야 한다: {kind!r}")
        caps = require_list(meta, "capabilities")
        if not caps:
            raise SourceError("capabilities 가 비어 있다. 능력 이름이 하나 이상 필요하다")
        check_capability_names(caps)
        enabled = optional_bool(meta, "enabled", True)
        return Source(
            name=name,
            description=require_text(meta, "description"),
            access=require_text(meta, "access"),
            kind=kind,
            capabilities=caps,
            enabled=enabled,
            health=require_text(meta, "health", required=False),
            path=path,
        )
    except SourceError:
        raise
    except RegistryError as exc:
        raise SourceError(str(exc)) from exc


def load_sources(root: Path) -> SourceLoad:
    items, rejected, error = scan_directory(root, SOURCE_FILE, parse_source)
    return SourceLoad(tuple(items), tuple(rejected), error)
