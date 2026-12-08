"""Every command in tests/corpus/pretool/<guard>.jsonl against that guard.

Each line is `{"expect": "block"|"pass", "command", "origin", "note"}`.
`origin` is the bot whose call the sample came from, or "synthetic".
`{root}`, `{venv}` and `{site}` are filled with a dependency tree built under
the test's temporary directory, because the guard only blocks paths that
exist.

A false block found in a guard log goes here as a "pass" line before the
guard is changed, so the same command form cannot come back.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.guard.pretool.vendor_path_guard import bash_hit

CORPUS = Path(__file__).resolve().parent.parent / "corpus" / "pretool"


def _samples(name: str) -> list[dict[str, Any]]:
    lines = (CORPUS / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


VENDOR = _samples("vendor_path_guard")


def test_corpus_has_both_blockable_and_passable_items() -> None:
    expects = {sample["expect"] for sample in VENDOR}
    assert expects == {"block", "pass"}


@pytest.mark.parametrize("sample", VENDOR, ids=[s["note"] for s in VENDOR])
def test_dependency_copy_guard_corpus(sample: dict[str, Any], tmp_path: Path) -> None:
    venv = tmp_path / "venv"
    site = venv / "lib" / "python3.14" / "site-packages"
    site.mkdir(parents=True)
    (site / "x.py").write_text("combine\n")
    (tmp_path / "src").mkdir()
    command = sample["command"].format(root=tmp_path, venv=venv, site=site)
    hit = bash_hit(command)
    if sample["expect"] == "pass":
        assert hit is None, f"막지 않아야 할 명령을 막았다 : {command}"
    else:
        assert hit is not None, f"막아야 할 명령을 통과시켰다 : {command}"
