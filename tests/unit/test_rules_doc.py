"""Guards the rules document: device paths in the table exist and AGENTS.md stays an index."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RULES_DOC = REPO_ROOT / "docs" / "coding-rules.md"
AGENTS_MD = REPO_ROOT / "AGENTS.md"
AGENTS_MD_MAX_LINES = 150
PATH_SUFFIXES = (".py", ".sh", ".yml", ".yaml", ".toml", ".json", ".md")
ENFORCED_STATUS = "기존"
PLANNED_MARKER = "신규"


def parse_rule_rows(text: str) -> list[tuple[str, str, str]]:
    rows = []
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 5 and re.fullmatch(r"[A-Z]+-\d+", cells[0]):
            rows.append((cells[0], cells[3], cells[4]))
    return rows


def device_paths(device_cell: str) -> list[str]:
    existing_part = device_cell.split(PLANNED_MARKER)[0]
    tokens = re.findall(r"`([^`]+)`", existing_part)
    paths = []
    for token in tokens:
        first = token.split()[0]
        if "/" in first or first.endswith(PATH_SUFFIXES):
            paths.append(first)
    return paths


def missing_device_paths(text: str, root: Path) -> list[str]:
    missing = []
    for rule_id, device, status in parse_rule_rows(text):
        if not status.startswith(ENFORCED_STATUS):
            continue
        for path in device_paths(device):
            if not (root / path).exists():
                missing.append(f"{rule_id}: {path}")
    return missing


def test_rules_table_has_rows():
    assert len(parse_rule_rows(RULES_DOC.read_text(encoding="utf-8"))) >= 29


def test_enforced_rules_have_existing_device_paths():
    assert missing_device_paths(RULES_DOC.read_text(encoding="utf-8"), REPO_ROOT) == []


def test_missing_device_path_is_detected(tmp_path):
    table = "| X-1 | rule | how | `tools/nope.py` | 기존 |\n| X-2 | rule | how | `tools/later.py` | 신규 |\n"
    assert missing_device_paths(table, tmp_path) == ["X-1: tools/nope.py"]


def test_agents_md_stays_within_line_limit():
    lines = len(AGENTS_MD.read_text(encoding="utf-8").splitlines())
    assert lines <= AGENTS_MD_MAX_LINES, f"AGENTS.md has {lines} lines, limit {AGENTS_MD_MAX_LINES}"


def test_claude_md_imports_agents_md():
    assert (REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8").strip() == "@AGENTS.md"
