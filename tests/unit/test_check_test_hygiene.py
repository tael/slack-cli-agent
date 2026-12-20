"""Checks that the test hygiene ratchet flags growth in sleeps and subprocess uses and passes otherwise."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

hygiene = importlib.import_module("check_test_hygiene")
BASELINE = hygiene.BASELINE
compare = hygiene.compare
run = hygiene.run
save = hygiene.save
scan_source = hygiene.scan_source
scan_tree = hygiene.scan_tree
tightened = hygiene.tightened
to_counts = hygiene.to_counts

CLEAN = "def test_a():\n    assert 1\n"
SLEEPY = "import time\n\n\ndef test_a():\n    time.sleep(1)\n"
FROM_SLEEP = "from time import sleep\n\n\ndef test_a():\n    sleep(1)\n"
SPAWNY = "import subprocess\n\n\ndef test_a():\n    subprocess.run(['x'])\n"
FROM_SPAWN = "from subprocess import run\n\n\ndef test_a():\n    run(['x'])\n"
LITERAL = 'TEXT = "import subprocess; subprocess.run(); time.sleep(1)"\n# time.sleep(2)\n'


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "tests" / "unit"
    root.mkdir(parents=True)
    for name, source in files.items():
        (root / name).write_text(source, encoding="utf-8")
    return root


def _run(tmp_path: Path, files: dict[str, str], baseline: dict[str, dict[str, int]]) -> int:
    root = _tree(tmp_path, files)
    path = tmp_path / "baseline.json"
    save(path, baseline)
    return run(root, tmp_path, path, update=False, init=False)


def test_new_sleep_fails(tmp_path: Path, capsys) -> None:
    assert _run(tmp_path, {"test_a.py": SLEEPY}, {}) == 1
    assert "tests/unit/test_a.py:5" in capsys.readouterr().out


def test_new_subprocess_fails(tmp_path: Path, capsys) -> None:
    assert _run(tmp_path, {"test_a.py": SPAWNY}, {}) == 1
    assert "tests/unit/test_a.py:1" in capsys.readouterr().out


def test_baseline_growth_fails(tmp_path: Path) -> None:
    baseline = {"tests/unit/test_a.py": {"sleep": 1}}
    assert _run(tmp_path, {"test_a.py": SLEEPY + "    time.sleep(2)\n"}, baseline) == 1


def test_shrink_passes_and_hints(tmp_path: Path, capsys) -> None:
    baseline = {"tests/unit/test_a.py": {"sleep": 2}}
    assert _run(tmp_path, {"test_a.py": SLEEPY}, baseline) == 0
    assert "--update-baseline" in capsys.readouterr().out


def test_same_passes(tmp_path: Path) -> None:
    baseline = {"tests/unit/test_a.py": {"sleep": 1}}
    assert _run(tmp_path, {"test_a.py": SLEEPY}, baseline) == 0


def test_imported_forms_are_counted() -> None:
    assert len(scan_source(FROM_SLEEP)["sleep"]) == 1
    assert len(scan_source(FROM_SPAWN)["subprocess"]) == 2


def test_literals_and_comments_are_ignored() -> None:
    assert scan_source(LITERAL) == {"sleep": [], "subprocess": []}


def test_update_only_lowers(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"test_a.py": SLEEPY, "test_b.py": CLEAN})
    found = scan_tree(root, tmp_path)
    baseline = {"tests/unit/test_a.py": {"sleep": 3}, "tests/unit/test_b.py": {"sleep": 1}}
    assert tightened(found, baseline) == {"tests/unit/test_a.py": {"sleep": 1}}
    assert tightened(found, {}) == {}
    assert compare(found, to_counts(found)) == ([], [])


@pytest.mark.slow
def test_repo_matches_its_baseline() -> None:
    found = scan_tree(REPO_ROOT / "tests" / "unit", REPO_ROOT)
    problems, _ = compare(found, json.loads(BASELINE.read_text(encoding="utf-8")))
    assert problems == []
