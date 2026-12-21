"""The hot-file list is one config file whose entries all exist in the repository."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG = REPO_ROOT / ".github" / "hot-files.txt"


def _entries() -> list[str]:
    lines = (line.strip() for line in CONFIG.read_text(encoding="utf-8").splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def test_config_lists_hot_files() -> None:
    assert _entries()


def test_every_listed_file_exists_once() -> None:
    entries = _entries()
    assert len(entries) == len(set(entries))
    assert [e for e in entries if not (REPO_ROOT / e).is_file()] == []


def test_workflow_reads_the_config_and_report_script() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "hot-files.yml").read_text(encoding="utf-8")
    assert ".github/hot-files.txt" in workflow
    assert "tools/hot_files_report.sh" in workflow
    assert (REPO_ROOT / "tools" / "hot_files_report.sh").is_file()
