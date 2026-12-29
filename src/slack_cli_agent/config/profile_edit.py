"""Self-service edits of a profile's non-secret engine options.

Only a fixed set of keys may be read or written, and any path segment that
names a credential or a privilege-widening setting is refused first.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core.errors import ConfigError
from ..core.secrets import redact
from ..core.timezones import KST
from ..storage.atomic_file import file_lock, write_text_atomic
from . import gemini_worker
from .profile import Profile, validate_profile_name

log = logging.getLogger(__name__)

#: Substring match per path segment, case-insensitive.
SECRET_PARTS = ("token", "secret", "key", "credential", "oauth", "password")
ESCALATION_PARTS = (
    "binary", "env", "settings", "hooks", "mcp", "permission",
    "allowed_tools", "disallowed_tools", "tool_allowlist",
)

#: Whole-segment match, case-insensitive. Codex isolation is decided by the owner.
WRITE_DENIED_SEGMENTS = ("sandbox", "network")

#: Exact boolean `settings.` keys that `set` may write; every other one stays refused.
WRITABLE_SETTINGS = frozenset({"settings.chat_fast_path"})

_ENGINES = ("primary_engine", "fallback_engine")

#: Process-env switches that `get` may read (never `set`). Name -> reader of the effective state.
READ_ONLY_FLAGS: dict[str, Callable[[], bool]] = {gemini_worker.ENABLED_ENV: gemini_worker.enabled}
_BACKUP_TAIL = r"\.bak-\d{8}-\d{6}(?:-\d+)?"


class KeyRejected(Exception):
    """The key is not editable; carries the key name only."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


_MISSING = object()


@dataclass(frozen=True)
class EditResult:
    key: str
    before: Any
    after: Any
    backup: Path | None
    wrote: bool


def split_key(dotted: str) -> list[str]:
    segments = dotted.split(".")
    if not dotted or any(not seg.strip() for seg in segments):
        raise KeyRejected(dotted)
    return segments


def _denied_segment(segment: str) -> bool:
    lowered = segment.lower()
    return any(part in lowered for part in SECRET_PARTS + ESCALATION_PARTS)


def _allowed_shape(segments: Sequence[str]) -> bool:
    if segments[0] not in _ENGINES:
        return False
    if len(segments) == 2:
        return segments[1] == "model"
    return len(segments) >= 3 and segments[1] == "options"


def check_key(dotted: str, *, write: bool = False) -> list[str]:
    """Segments of an editable key; raises KeyRejected otherwise."""
    segments = split_key(dotted)
    if write and dotted in WRITABLE_SETTINGS:
        return segments
    if any(_denied_segment(seg) for seg in segments) or not _allowed_shape(segments):
        raise KeyRejected(dotted)
    if write and any(seg.strip().lower() in WRITE_DENIED_SEGMENTS for seg in segments):
        raise KeyRejected(dotted)
    return segments


def _nested_denied_key(value: Any) -> str | None:
    if isinstance(value, Mapping):
        for name, inner in value.items():
            if _denied_segment(str(name)):
                return str(name)
            found = _nested_denied_key(inner)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _nested_denied_key(item)
            if found:
                return found
    return None


def locate_profile(name: str, search_dirs: Sequence[Path]) -> Path:
    name = validate_profile_name(name)
    for base in search_dirs:
        candidate = base / f"{name}.json"
        if candidate.is_file():
            return candidate
    raise ConfigError(f"프로필 {redact(name)} 을 찾지 못했다")


def load_data(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"프로필 파일을 읽지 못했다 : {path.name}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"프로필 최상위가 객체가 아니다 : {path.name}")
    return data


def _dump(data: Mapping[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _lookup(data: Mapping[str, Any], segments: Sequence[str]) -> Any:
    node: Any = data
    for seg in segments:
        if not isinstance(node, Mapping) or seg not in node:
            return _MISSING
        node = node[seg]
    return node


def _assign(data: dict[str, Any], segments: Sequence[str], value: Any) -> None:
    node: Any = data
    for index, seg in enumerate(segments[:-1]):
        if not isinstance(node, dict):
            raise ConfigError(f"{'.'.join(segments[:index])} 가 객체가 아니라 값을 넣을 수 없다")
        if seg not in node:
            if index == 0:
                raise ConfigError(f"{seg} 블록이 프로필에 없다")
            node[seg] = {}
        node = node[seg]
    if not isinstance(node, dict):
        raise ConfigError(f"{'.'.join(segments[:-1])} 가 객체가 아니라 값을 넣을 수 없다")
    node[segments[-1]] = value


def _problems(data: Mapping[str, Any]) -> list[str]:
    try:
        return Profile.from_dict(copy.deepcopy(dict(data))).validate()
    except ConfigError as exc:
        return [str(exc)]


def _backup_path(path: Path, now: datetime) -> Path:
    stamp = now.astimezone(KST).strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.bak-{stamp}")
    index = 1
    while candidate.exists():
        index += 1
        candidate = path.with_name(f"{path.name}.bak-{stamp}-{index}")
    return candidate


def _mode_of(path: Path) -> int:
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return 0o600


def _write_keeping_mode(path: Path, text: str, mode: int) -> None:
    # The umask trims the staging mode, so set the exact bits afterwards.
    write_text_atomic(path, text, mode=mode)
    os.chmod(path, mode)


def _backup(path: Path, now: datetime) -> Path:
    target = _backup_path(path, now)
    _write_keeping_mode(target, path.read_text(encoding="utf-8"), _mode_of(path))
    return target


def parse_value(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError("값이 올바른 JSON 이 아니다") from exc


def set_value(
    path: Path, dotted: str, raw_value: str, *, dry_run: bool = False, now: datetime | None = None,
) -> EditResult:
    segments = check_key(dotted, write=True)
    value = parse_value(raw_value)
    if dotted in WRITABLE_SETTINGS and not isinstance(value, bool):
        raise ConfigError(f"{dotted} 에는 true 나 false 만 쓸 수 있다")
    nested = _nested_denied_key(value)
    if nested:
        raise KeyRejected(nested)
    stamp = now or datetime.now(KST)
    with file_lock(path):
        data = load_data(path)
        before = _lookup(data, segments)
        updated = copy.deepcopy(data)
        _assign(updated, segments, value)
        problems = _problems(updated)
        if problems:
            raise ConfigError("프로필 검증에 실패해 쓰지 않았다 : " + " / ".join(problems))
        if dry_run:
            return EditResult(dotted, before, value, None, False)
        mode = _mode_of(path)
        backup = _backup(path, stamp)
        _write_keeping_mode(path, _dump(updated), mode)
    log.info("프로필 %s 의 %s 변경 : %r -> %r (백업 %s)", path.name, dotted, before, value, backup.name)
    return EditResult(dotted, before, value, backup, True)


def backup_file(path: Path, name: str) -> Path:
    stem = re.escape(path.name)
    if (
        not name
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or not re.fullmatch(stem + _BACKUP_TAIL, name)
    ):
        raise ConfigError("백업 파일명이 올바르지 않다. 같은 디렉터리의 이름만 줄 수 있다")
    target = path.with_name(name)
    if not target.is_file():
        raise ConfigError(f"백업 파일이 없다 : {name}")
    return target


def restore(path: Path, name: str, *, now: datetime | None = None) -> EditResult:
    source = backup_file(path, name)
    stamp = now or datetime.now(KST)
    with file_lock(path):
        text = source.read_text(encoding="utf-8")
        try:
            restored = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError("백업 파일이 올바른 JSON 이 아니다") from exc
        if not isinstance(restored, dict):
            raise ConfigError("백업 파일 최상위가 객체가 아니다")
        problems = _problems(restored)
        if problems:
            raise ConfigError("백업 내용의 검증에 실패해 복원하지 않았다 : " + " / ".join(problems))
        mode = _mode_of(path)
        backup = _backup(path, stamp)
        _write_keeping_mode(path, text, mode)
    log.info("프로필 %s 을 %s 로 복원 (직전 상태 백업 %s)", path.name, name, backup.name)
    return EditResult(name, _MISSING, _MISSING, backup, True)


def _without_denied_keys(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _without_denied_keys(v) for k, v in value.items() if not _denied_segment(str(k))}
    if isinstance(value, list):
        return [_without_denied_keys(item) for item in value]
    return value


def _visible_options(options: Any, prefix: str) -> dict[str, Any]:
    shown: dict[str, Any] = {}
    if not isinstance(options, Mapping):
        return shown
    for name, value in options.items():
        if _denied_segment(str(name)):
            continue
        key = f"{prefix}.{name}"
        if isinstance(value, Mapping):
            shown.update(_visible_options(value, key))
        else:
            shown[key] = _without_denied_keys(value)
    return shown


def summary(path: Path) -> dict[str, Any]:
    data = load_data(path)
    out: dict[str, Any] = {}
    for engine in _ENGINES:
        block = data.get(engine)
        if not isinstance(block, Mapping):
            out[engine] = None
            continue
        out[engine] = {
            "type": block.get("type"),
            "model": block.get("model"),
            "options": _visible_options(block.get("options"), f"{engine}.options"),
        }
    return out


def get_value(path: Path, dotted: str) -> Any:
    flag = READ_ONLY_FLAGS.get(dotted)
    if flag is not None:
        return flag()
    segments = check_key(dotted)
    value = _lookup(load_data(path), segments)
    if value is _MISSING:
        raise ConfigError(f"{dotted} 값이 프로필에 없다")
    if _nested_denied_key(value):
        raise KeyRejected(dotted)
    return value


def render(value: Any) -> str:
    if value is _MISSING:
        return "(없음)"
    return redact(json.dumps(value, ensure_ascii=False))

