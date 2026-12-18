"""Every SCA_ token in the code is listed in docs/env-vars.md, and every listed name is still in the code."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
REGISTRY = REPO / "docs" / "env-vars.md"
SCANNED_ROOTS = ("src", "tools", "scripts", ".github", ".beads/hooks")
TOKEN = re.compile(r"(?<![A-Z0-9])SCA_[A-Z0-9_]+")
ROW = re.compile(r"^\| `(SCA_[A-Z0-9_]+)` \| (.+?) \| (.+) \|$")


def _tracked_files() -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "ls-files", *SCANNED_ROOTS],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return [
            path
            for root in SCANNED_ROOTS
            for path in sorted((REPO / root).rglob("*"))
            if path.is_file() and "__pycache__" not in path.parts
        ]
    return [REPO / line for line in out.splitlines() if line]


def _code_tokens() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in _tracked_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for token in TOKEN.findall(text):
            found.setdefault(token, set()).add(str(path.relative_to(REPO)))
    return found


def _registry_rows() -> dict[str, tuple[str, list[str]]]:
    rows: dict[str, tuple[str, list[str]]] = {}
    for line in REGISTRY.read_text(encoding="utf-8").splitlines():
        match = ROW.match(line)
        if match:
            name, purpose, places = match.groups()
            assert name not in rows, f"{name} is listed twice"
            rows[name] = (purpose, re.findall(r"`([^`]+)`", places))
    return rows


def test_every_sca_token_in_the_code_is_registered() -> None:
    unregistered = sorted(set(_code_tokens()) - set(_registry_rows()))
    assert unregistered == [], f"add to docs/env-vars.md: {unregistered}"


def test_every_registered_name_is_still_in_the_code() -> None:
    stale = sorted(set(_registry_rows()) - set(_code_tokens()))
    assert stale == [], f"remove from docs/env-vars.md: {stale}"


def test_registered_locations_are_the_files_that_contain_the_name() -> None:
    code = _code_tokens()
    wrong = {
        name: sorted(set(places) ^ code[name])
        for name, (_, places) in _registry_rows().items()
        if name in code and set(places) != code[name]
    }
    assert wrong == {}


def test_registry_rows_state_a_purpose() -> None:
    assert all(purpose.strip() for purpose, _ in _registry_rows().values())


def test_sprint_additions_are_registered() -> None:
    rows = _registry_rows()
    for name in ("SCA_CLAUDE_ACCOUNT_PIN", "SCA_LANGFUSE_TRACE_ID", "SCA_REQUEST_RECEIVED_AT"):
        assert name in rows
