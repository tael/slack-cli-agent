"""Checks that atomic replacement has one implementation and that the checker finds a second one."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from repo_scan_cache import share_repo_scan

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

from check_atomic_write import DEFAULT_ROOTS, offenders  # noqa: E402


def _check(tmp_path: Path, source: str, allowed: frozenset[str] = frozenset()) -> list[str]:
    (tmp_path / "m.py").write_text(source, encoding="utf-8")
    return offenders([tmp_path], tmp_path, allowed)


@pytest.mark.slow
def test_repo_replaces_files_atomically_in_one_place(monkeypatch: pytest.MonkeyPatch) -> None:
    share_repo_scan(monkeypatch)
    found = offenders([REPO_ROOT / r for r in DEFAULT_ROOTS], REPO_ROOT)
    assert found == [], "\n".join(found)


@pytest.mark.parametrize(
    "source",
    [
        "def f(tmp, path):\n    tmp.write_text('x')\n    os.replace(tmp, path)\n",
        "def f(tmp, path):\n    tmp.write_text('x')\n    tmp.replace(path)\n",
        "def f(tmp, p):\n    with open(tmp, 'w') as h:\n        h.write('x')\n    os.rename(tmp, p)\n",
        "def f(tmp, p):\n    with tmp.open('wb') as h:\n        h.write(b'x')\n    shutil.move(tmp, p)\n",
        "def f(tmp, p):\n    tmp.write_bytes(b'x')\n    tmp.rename(p)\n",
        "def f(d, p):\n    fd, name = tempfile.mkstemp(dir=d)\n    os.replace(name, p)\n",
        "def f(d, p):\n    h = tempfile.NamedTemporaryFile(dir=d)\n    os.replace(h.name, p)\n",
        "tmp.write_text('x')\nos.replace(tmp, path)\n",
    ],
)
def test_a_hand_rolled_replace_is_flagged_once(tmp_path: Path, source: str) -> None:
    assert len(_check(tmp_path, source)) == 1


@pytest.mark.parametrize(
    "source",
    [
        "def f(a, b):\n    os.replace(a, b)\n",
        "def f(text):\n    return text.replace('a', 'b')\n",
        "def f(x):\n    return dataclasses.replace(x, a=1)\n",
        "def f(self, claimed):\n    self._path.rename(claimed)\n",
        "def f(tmp):\n    tmp.write_text('x')\n",
        "def f(tmp, p):\n    with open(tmp) as h:\n        h.read()\n    os.replace(tmp, p)\n",
        "def f(tmp, p):\n    tmp.write_text('x')\n\n\ndef g(tmp, p):\n    os.replace(tmp, p)\n",
    ],
)
def test_other_calls_are_not_flagged(tmp_path: Path, source: str) -> None:
    assert _check(tmp_path, source) == []


def test_an_allowed_file_is_skipped(tmp_path: Path) -> None:
    source = "def f(tmp, path):\n    tmp.write_text('x')\n    os.replace(tmp, path)\n"
    assert _check(tmp_path, source, frozenset({"m.py"})) == []
