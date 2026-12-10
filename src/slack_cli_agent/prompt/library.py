# A missing or empty prompt file raises rather than falling back to a default:
# answering without its guard text is a failure, not a degraded mode.
# Files are reread on every request so edits take effect without a restart.
# The state directory always wins over the package-bundled defaults so an
# operator's edit is not shadowed by a package upgrade.

from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path

from ..core.errors import MissingPromptError

PACKAGE_DEFAULTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "prompts"


class PromptLibrary:
    def __init__(
        self,
        prompts_dir: Path,
        placeholders: Mapping[str, str] | None = None,
        defaults_dir: Path | None = None,
        file_placeholders: Collection[str] = (),
    ) -> None:
        self._dir = prompts_dir
        self._defaults_dir = defaults_dir if defaults_dir is not None else PACKAGE_DEFAULTS_DIR
        self._placeholders = dict(placeholders or {})
        # Slots whose value is the prompt file of the same name.
        # A missing file raises: a guard slot left unfilled would drop the guard.
        self._file_placeholders = tuple(file_placeholders)

    def text(self, name: str, keep_slots: Collection[str] = ()) -> str:
        text = self._fill(self._read(name), keep_slots)
        for key in self._file_placeholders:
            slot = f"<<{key}>>"
            if key in keep_slots or slot not in text:
                continue
            text = text.replace(slot, self._fill(self._read(key), keep_slots))
        return text

    def _fill(self, text: str, keep_slots: Collection[str]) -> str:
        for key, value in self._placeholders.items():
            if key in keep_slots:
                continue
            text = text.replace(f"<<{key}>>", value)
        return text

    def resolve(self, name: str) -> Path:
        """The file `text(name)` reads: the state dir copy, else the package default."""
        filename = f"{name.lower()}.md"
        path = self._dir / filename
        return path if path.is_file() else self._defaults_dir / filename

    def _read(self, name: str) -> str:
        path = self.resolve(name)
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise MissingPromptError(f"프롬프트 파일을 읽지 못했다: {path}") from exc
        if not raw.strip():
            raise MissingPromptError(f"프롬프트 파일이 비어 있다: {path}")
        return raw
