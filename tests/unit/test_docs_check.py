"""Checks that the document check holds for the repo and flags each kind of violation."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

docs = importlib.import_module("check_docs")


def _tree(root: Path, files: dict[str, str]) -> Any:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return docs.measure(root)


def test_repo_documents_hold_the_baseline() -> None:
    assert docs.compare(docs.measure(REPO_ROOT), docs.load(docs.BASELINE)) == []


def test_only_missing_relative_targets_are_broken(tmp_path: Path) -> None:
    found = _tree(
        tmp_path,
        {
            "README.md": "[a](docs/a.md#part) [web](https://example.com/x.md) [here](#here) [gone](docs/gone.md)\n",
            "docs/a.md": "[root](/README.md) `[code](no.md)`\n\n```\n[fence](no.md)\n```\n\n[up](../none.md)\n",
        },
    )
    assert found.broken_links == ["README.md: docs/gone.md", "docs/a.md: ../none.md"]


def test_a_document_is_reached_through_another_document(tmp_path: Path) -> None:
    found = _tree(
        tmp_path,
        {
            "AGENTS.md": "[a](docs/a.md)",
            "docs/a.md": "`docs/한글.md`",
            "docs/한글.md": "",
            "docs/lone.md": "[self](lone.md)",
            "docs/not-a.md": "",
        },
    )
    assert found.unreachable == ["docs/lone.md", "docs/not-a.md"]


def test_line_citations_are_counted_except_for_the_frozen_upstream(tmp_path: Path) -> None:
    found = _tree(tmp_path, {"README.md": "core/worker.py:12, tools/x.sh:3-9, bot.py:3836, worker.py 12:30\n"})
    assert found.line_citations == {"README.md": 2}


def test_new_violations_and_a_stale_baseline_both_fail() -> None:
    baseline = docs.Findings(unreachable=["docs/old.md"], line_citations={"docs/x.md": 2})
    assert docs.compare(baseline, baseline) == []
    worse = docs.Findings(["d: t"], ["docs/new.md", "docs/old.md"], {"docs/x.md": 3})
    assert len(docs.compare(worse, baseline)) == 3
    assert len(docs.compare(docs.Findings(), baseline)) == 2


def test_update_never_adds_or_raises_an_entry() -> None:
    now = docs.Findings(unreachable=["docs/new.md"], line_citations={"docs/x.md": 5, "docs/y.md": 1})
    baseline = docs.Findings(unreachable=["docs/old.md"], line_citations={"docs/x.md": 2})
    assert docs.tightened(now, baseline) == docs.Findings(line_citations={"docs/x.md": 2})
