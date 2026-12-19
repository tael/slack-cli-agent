"""Standing-knowledge budget check and the 30-day retire audit."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.prompt import knowledge_budget, knowledge_retire

WHEN = "<!-- when: 가, 나 -->\n"


def _write(directory: Path, name: str, size: int, when: bool = False) -> Path:
    path = directory / name
    head = WHEN if when else ""
    path.write_text(head + "a" * (size - len(head)), encoding="utf-8")
    return path


def _knowledge(tmp_path: Path) -> Path:
    directory = tmp_path / "persona" / "knowledge"
    directory.mkdir(parents=True)
    return directory


class TestBudget:
    def test_small_standing_files_pass(self, tmp_path: Path) -> None:
        directory = _knowledge(tmp_path)
        _write(directory, "_a.md", 4096)
        assert knowledge_budget.check_budget(directory).ok

    def test_a_total_over_24kb_of_standing_files_fails(self, tmp_path: Path) -> None:
        directory = _knowledge(tmp_path)
        for i in range(7):
            _write(directory, f"_s{i}.md", 3600)
        report = knowledge_budget.check_budget(directory)
        assert report.total == 25200 > knowledge_budget.STANDING_TOTAL_LIMIT
        assert any("합계" in p for p in report.problems)
        assert not any("when:" in p for p in report.problems)

    def test_a_total_of_exactly_24kb_passes(self, tmp_path: Path) -> None:
        directory = _knowledge(tmp_path)
        for i in range(6):
            _write(directory, f"_s{i}.md", 4096)
        assert knowledge_budget.check_budget(directory).ok

    def test_a_file_over_4kb_without_when_fails_by_name(self, tmp_path: Path) -> None:
        directory = _knowledge(tmp_path)
        _write(directory, "_big.md", 4097)
        report = knowledge_budget.check_budget(directory)
        assert report.problems == ("_big.md : 4097B 로 4096B 를 넘고 첫 줄에 when: 이 없다",)

    def test_a_big_file_with_when_passes_and_stays_out_of_the_total(self, tmp_path: Path) -> None:
        directory = _knowledge(tmp_path)
        _write(directory, "_big.md", 30000, when=True)
        report = knowledge_budget.check_budget(directory)
        assert report.ok
        assert report.total == 0

    def test_the_cli_exit_code_follows_the_result(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        directory = _knowledge(tmp_path)
        _write(directory, "_big.md", 5000)
        assert knowledge_budget.main(["--state-dir", str(tmp_path)]) == 1
        assert "실패" in capsys.readouterr().out
        (directory / "_big.md").unlink()
        assert knowledge_budget.main(["--state-dir", str(tmp_path)]) == 0


class TestRetireAudit:
    def _old(self, path: Path, days: int) -> None:
        stamp = time.time() - days * 86400
        os.utime(path, (stamp, stamp))

    def test_only_old_when_files_are_candidates(self, tmp_path: Path) -> None:
        directory = _knowledge(tmp_path)
        self._old(_write(directory, "_old_when.md", 100, when=True), 31)
        self._old(_write(directory, "_old_standing.md", 100), 90)
        _write(directory, "_fresh_when.md", 100, when=True)
        found = knowledge_retire.archive_candidates(directory)
        assert [p.name for p in found] == ["_old_when.md"]

    def test_default_run_only_reports(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        directory = _knowledge(tmp_path)
        self._old(_write(directory, "_old.md", 100, when=True), 40)
        assert knowledge_retire.main(["--state-dir", str(tmp_path)]) == 0
        assert "_old.md" in capsys.readouterr().out
        assert (directory / "_old.md").exists()

    def test_apply_moves_the_candidates_to_the_archive(self, tmp_path: Path) -> None:
        directory = _knowledge(tmp_path)
        self._old(_write(directory, "_old.md", 100, when=True), 40)
        knowledge_retire.main(["--state-dir", str(tmp_path), "--apply"])
        assert not (directory / "_old.md").exists()
        assert (tmp_path / "persona" / "archive" / "knowledge" / "_old.md").exists()


class TestStateDirRequired:
    @pytest.mark.parametrize("module", [knowledge_budget, knowledge_retire])
    def test_missing_state_dir_is_a_clear_usage_error(
        self, module: Any, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            module.main([])
        assert exc.value.code == 2
        assert "--state-dir" in capsys.readouterr().err
