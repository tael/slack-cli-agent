"""Checks that the package has no import cycle and that the detector finds one."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_import_cycles import PACKAGE_ROOT, find_cycles  # noqa: E402 - tools dir is put on sys.path above


def _package(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / "pkg" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


@pytest.mark.slow
def test_the_package_has_no_import_cycle() -> None:
    assert find_cycles(PACKAGE_ROOT, "slack_cli_agent") == []


def test_a_top_level_cycle_is_found(tmp_path: Path) -> None:
    _package(tmp_path, {"__init__.py": "", "a.py": "from . import b\n", "b.py": "from .a import x\n"})
    assert find_cycles(tmp_path, "pkg") == [["pkg.a", "pkg.b"]]


def test_a_function_level_cycle_is_found(tmp_path: Path) -> None:
    _package(tmp_path, {"__init__.py": "", "a.py": "def f():\n    import pkg.b\n", "b.py": "from pkg import a\n"})
    assert find_cycles(tmp_path, "pkg") == [["pkg.a", "pkg.b"]]


def test_a_type_checking_only_edge_is_not_a_cycle(tmp_path: Path) -> None:
    _package(tmp_path, {
        "__init__.py": "",
        "a.py": "from . import b\n",
        "b.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from . import a\n",
    })
    assert find_cycles(tmp_path, "pkg") == []
