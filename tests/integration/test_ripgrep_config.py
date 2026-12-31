"""The bundled ripgrep config, run with the arguments the engine's Glob and Grep tools pass."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from slack_cli_agent.engine.environment import RIPGREP_CONFIG_FILE

RG = shutil.which("rg")
GLOB_TOOL = ("--files", "--no-ignore", "--hidden", "--sort=modified")

GENERATED = (
    ".git/objects/ab/note.txt",
    "ios/dd/Index.noindex/DataStore/note.txt",
    "ios/dd/Build/Intermediates.noindex/app/note.txt",
    "server/target/debug/deps/note.txt",
    "server/target/debug/incremental/app/note.txt",
    "server/target/aarch64-apple-ios/release/deps/note.txt",
)
WANTED = (
    ".git/logs/note.txt",
    "ios/dd/Build/Products/note.txt",
    "server/target/debug/build/app/out/note.txt",
    "server/src/deps/note.txt",
    "objects/note.txt",
)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for name in GENERATED + WANTED:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("needle\n", encoding="utf-8")
    return tmp_path


@pytest.mark.skipif(RG is None, reason="ripgrep 이 없는 장비")
@pytest.mark.parametrize("arguments", [GLOB_TOOL, ("--hidden", "--no-ignore", "-l", "needle")])
def test_searches_skip_generated_trees_and_keep_the_rest(tree: Path, arguments: tuple[str, ...]) -> None:
    assert RG is not None
    done = subprocess.run(
        [RG, *arguments, "."], cwd=tree, capture_output=True, text=True, timeout=20, check=True,
        env={**os.environ, "RIPGREP_CONFIG_PATH": str(RIPGREP_CONFIG_FILE)},
    )
    assert {line.removeprefix("./") for line in done.stdout.splitlines()} == set(WANTED)
