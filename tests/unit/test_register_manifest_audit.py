"""The plist produced by the manifest-audit registrar.

It had no test, and an XML comment is easy to make malformed: a comment body
cannot contain a double hyphen, so a line wrapped with one turns the whole plist
into something launchd will not load. The shell runs with a fake launchctl and a
temporary HOME, and the plist it writes is parsed.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fake_exec import write_fake

REPO = Path(__file__).resolve().parents[2]
REGISTRAR = REPO / "tools" / "register-manifest-audit.sh"


@pytest.fixture
def generated_plist(tmp_path: Path) -> dict[str, Any]:
    (tmp_path / "Library" / "LaunchAgents").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # A real launchctl call would touch this machine's services; mask it with a fake.
    write_fake(
        bin_dir / "launchctl",
        "#!/bin/bash\n"
        'echo "launchctl $*" >> "$HOME/launchctl.log"\n'
        "exit 0\n",
    )
    env = dict(os.environ, HOME=str(tmp_path), PATH=f"{bin_dir}:{os.environ['PATH']}")
    done = subprocess.run(
        ["/bin/bash", str(REGISTRAR), "testbot"], env=env, capture_output=True, text=True,
    )
    assert done.returncode == 0, done.stderr
    written = tmp_path / "Library" / "LaunchAgents" / "local.manifest-audit.plist"
    assert written.is_file(), done.stderr
    return plistlib.loads(written.read_bytes())


def test_the_plist_is_well_formed_xml(generated_plist: dict[str, Any]) -> None:
    assert generated_plist["Label"] == "local.manifest-audit"


def test_it_runs_once_a_day(generated_plist: dict[str, Any]) -> None:
    assert generated_plist["StartCalendarInterval"] == {"Hour": 10, "Minute": 0}


def test_it_passes_the_sending_bot_to_the_audit(generated_plist: dict[str, Any]) -> None:
    assert generated_plist["ProgramArguments"][-1] == "testbot"


def test_the_logs_go_under_that_bots_state_directory(generated_plist: dict[str, Any]) -> None:
    assert generated_plist["StandardOutPath"].endswith("/.testbot/logs/manifest-audit.out.log")
