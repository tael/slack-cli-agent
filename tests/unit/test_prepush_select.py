"""The push gate's test selection: related files only, and a cap that falls back."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[2] / "tools"


@pytest.fixture
def select_module(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(TOOLS))
    return importlib.import_module("prepush_select")


def _tree(root: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def test_a_changed_module_selects_the_tests_that_import_it(select_module, tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "src/pkg/mod.py": "",
            "tests/unit/test_a.py": "from pkg import mod\n",
            "tests/unit/test_b.py": "def f():\n    import pkg.mod\n",
            "tests/unit/test_c.py": "import json\n",
        },
    )
    assert select_module.select(tmp_path, ["src/pkg/mod.py"]) == ["tests/unit/test_a.py", "tests/unit/test_b.py"]


def test_a_changed_test_file_runs_even_when_nothing_else_changed(select_module, tmp_path: Path) -> None:
    _tree(tmp_path, {"tests/unit/test_a.py": "", "tests/unit/test_b.py": ""})
    assert select_module.select(tmp_path, ["tests/unit/test_a.py", "README.md"]) == ["tests/unit/test_a.py"]


def test_a_deleted_test_file_is_not_selected(select_module, tmp_path: Path) -> None:
    _tree(tmp_path, {"tests/unit/test_b.py": ""})
    assert select_module.select(tmp_path, ["tests/unit/test_gone.py"]) == []


def test_too_wide_a_mapping_falls_back_to_the_changed_tests(
    select_module, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(select_module, "MAX_RELATED", 2)
    files = {"src/pkg/core.py": "", "tests/unit/test_own.py": "from pkg import core\n"}
    files.update({f"tests/unit/test_user{i}.py": "from pkg import core\n" for i in range(4)})
    _tree(tmp_path, files)
    assert select_module.select(tmp_path, ["src/pkg/core.py", "tests/unit/test_own.py"]) == ["tests/unit/test_own.py"]


def test_the_selection_is_sorted_and_repeatable(select_module, tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {"src/pkg/m.py": "", "tests/unit/test_z.py": "import pkg.m\n", "tests/unit/test_a.py": "import pkg.m\n"},
    )
    first = select_module.select(tmp_path, ["src/pkg/m.py"])
    assert first == sorted(first) == select_module.select(tmp_path, ["src/pkg/m.py"])
