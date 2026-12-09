"""Wheel build: stamps the commit into the package and into the version."""

from __future__ import annotations

import sys
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from slack_cli_agent.build_stamp import COMMIT_ENV, STAMP_FILE, build_commit, build_version  # noqa: E402


class StampedBuildPy(build_py):
    """Writes the commit into the built package only; the source tree never holds a stamp."""

    def run(self) -> None:
        super().run()
        if self.editable_mode:
            return
        commit = build_commit(ROOT)
        if not commit:
            raise RuntimeError(
                f"빌드할 커밋을 알 수 없다. {COMMIT_ENV} 를 지정하거나 git 체크아웃에서 빌드한다"
            )
        (Path(self.build_lib) / "slack_cli_agent" / STAMP_FILE).write_text(commit + "\n", encoding="utf-8")


if __name__ == "__main__":
    setup(version=build_version(build_commit(ROOT)), cmdclass={"build_py": StampedBuildPy})
