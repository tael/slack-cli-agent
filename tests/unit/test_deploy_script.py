"""The deploy script, as far as a test can judge it without a second checkout.

What it can hold: the script parses, it is runnable, and the two file names it
shares with the running bot - the restart marker and the deploy target record -
are the ones the code reads. A name drifting apart on one side would leave the
deploy writing a file nobody looks at, which looks exactly like a deploy that
worked.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from slack_cli_agent.config.paths import StatePaths

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "deploy.sh"


def test_script_is_executable_and_parses() -> None:
    assert SCRIPT.is_file()
    assert SCRIPT.stat().st_mode & 0o111
    done = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_writes_the_file_names_the_bot_reads(tmp_path: Path) -> None:
    paths = StatePaths(root=tmp_path)
    body = SCRIPT.read_text(encoding="utf-8")
    for path in (paths.deploy_target, paths.apply_requests[0]):
        assert f'STATE_DIR/{path.name}"' in body


def test_unknown_argument_fails_without_touching_anything(tmp_path: Path) -> None:
    done = subprocess.run(
        ["bash", str(SCRIPT), "--bogus"],
        capture_output=True,
        text=True,
        timeout=60,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )
    assert done.returncode != 0
    assert "모르는 인자" in done.stdout
    assert list(tmp_path.iterdir()) == []
