"""Operational record of which app maps to which canonical source, and the audit that walks all of them.

The registry holds app IDs and workspace names. They are organization-specific, so they stay out
of the repository and live in `~/.slack-app-config/` with the same permissions as the config tokens.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_REGISTRY_PATH = Path.home() / ".slack-app-config" / "registry.json"


@dataclass(frozen=True)
class AppEntry:
    name: str
    workspace: str
    app_id: str
    manifest: Path


@dataclass(frozen=True)
class AuditFinding:
    name: str
    differences: tuple[str, ...]
    error: str = ""


class AppRegistry:

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or DEFAULT_REGISTRY_PATH

    @property
    def path(self) -> Path:
        return self._path

    def entries(self) -> list[AppEntry]:
        return [self._entry(name, row) for name, row in sorted(self._load().items())]

    def get(self, name: str) -> AppEntry | None:
        row = self._load().get(name)
        return None if row is None else self._entry(name, row)

    def register(self, entry: AppEntry) -> None:
        data = self._load()
        data[entry.name] = {
            "workspace": entry.workspace,
            "app_id": entry.app_id,
            "manifest": str(entry.manifest),
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        self._path.chmod(0o600)

    def is_configured(self) -> bool:
        """Whether the registry file exists at all."""
        return self._path.exists()

    def _load(self) -> dict[str, dict[str, str]]:
        # A missing file means no bot has been created yet, and a hand-edited
        # broken one must not stop the sweep over every other bot.
        if not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("앱 레지스트리를 읽지 못했다 : %s : %s", self._path, exc)
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}

    @staticmethod
    def _entry(name: str, row: dict[str, str]) -> AppEntry:
        return AppEntry(
            name=name,
            workspace=str(row.get("workspace", "")),
            app_id=str(row.get("app_id", "")),
            manifest=Path(str(row.get("manifest", ""))),
        )


def audit(
    entries: Iterable[AppEntry], compare: Callable[[AppEntry], Sequence[str]]
) -> list[AuditFinding]:
    """Collect differences across all entries; bots with none are left out.

    An exception is recorded only as that bot's finding: if one failure stopped the walk,
    the later bots could not be told apart from "no difference".
    """
    findings: list[AuditFinding] = []
    for entry in entries:
        try:
            differences = tuple(compare(entry))
        except Exception as exc:  # noqa: BLE001
            findings.append(AuditFinding(name=entry.name, differences=(), error=str(exc)))
            continue
        if differences:
            findings.append(AuditFinding(name=entry.name, differences=differences))
    return findings


def read_bot_token(state_dir: Path) -> str:
    """Read the bot token from the state directory; empty string if absent.

    Same lookup order as tools/templates/run.sh: the legacy `.slack_bot_token`, if present,
    is the token of the bot actually running.
    """
    old = state_dir / ".slack_bot_token"
    if old.is_file():
        return old.read_text(encoding="utf-8").strip()
    try:
        data = json.loads((state_dir / "credentials.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    return str(data.get("bot_token", "")) if isinstance(data, dict) else ""
