"""Test-file selection for a changed module (tools/pick_tests.py)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("pick_tests", REPO_ROOT / "tools" / "pick_tests.py")
assert _spec is not None and _spec.loader is not None
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
imported_names = _module.imported_names
module_name = _module.module_name
pick = _module.pick


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return tmp_path


def test_module_name_maps_src_paths_and_ignores_others() -> None:
    assert module_name("src/slack_cli_agent/a/b.py") == "slack_cli_agent.a.b"
    assert module_name("src/slack_cli_agent/a/__init__.py") == "slack_cli_agent.a"
    assert module_name("tools/x.py") is None
    assert module_name("src/slack_cli_agent/assets/agents/coder.md") is None


def test_the_same_named_test_file_comes_first(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"tests/unit/test_foo.py": "x = 1\n", "tests/unit/test_other.py": "x = 1\n"})
    picked, dropped = pick(["src/slack_cli_agent/foo.py"], root=root)
    assert (picked, dropped) == (["tests/unit/test_foo.py"], [])


def test_a_direct_import_counts_even_inside_a_function(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {
            "tests/unit/test_a.py": "def t():\n    from slack_cli_agent.foo import bar\n",
            "tests/unit/test_b.py": "import slack_cli_agent.foo\n",
            "tests/unit/test_c.py": 'TEXT = "from slack_cli_agent.foo import bar"\n',
            "tests/unit/test_d.py": "import slack_cli_agent.foobar\n",
        },
    )
    picked, _ = pick(["src/slack_cli_agent/foo.py"], root=root)
    assert picked == ["tests/unit/test_a.py", "tests/unit/test_b.py"]


def test_a_from_import_of_a_submodule_counts(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"tests/unit/test_a.py": "from slack_cli_agent import foo\n"})
    picked, _ = pick(["src/slack_cli_agent/foo.py"], root=root)
    assert picked == ["tests/unit/test_a.py"]


def test_the_limit_keeps_tier_one_and_reports_the_rest(tmp_path: Path) -> None:
    files = {f"tests/unit/test_u{i}.py": "import slack_cli_agent.foo\n" for i in range(4)}
    files["tests/unit/test_foo.py"] = "x = 1\n"
    root = _tree(tmp_path, files)
    picked, dropped = pick(["src/slack_cli_agent/foo.py"], root=root, limit=2)
    assert picked == ["tests/unit/test_foo.py", "tests/unit/test_u0.py"]
    assert dropped == ["tests/unit/test_u1.py", "tests/unit/test_u2.py", "tests/unit/test_u3.py"]


def test_a_changed_test_file_is_picked_as_is(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"tests/unit/test_x.py": "x = 1\n"})
    assert pick(["tests/unit/test_x.py"], root=root)[0] == ["tests/unit/test_x.py"]


def test_a_file_that_does_not_parse_imports_nothing() -> None:
    assert imported_names("def f(:\n") == set()
