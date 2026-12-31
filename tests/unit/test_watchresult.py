"""Background watch outcome is read from the __SCA_WATCH_EXIT__ marker, not from model tags."""

from __future__ import annotations

import logging
import textwrap
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.reliability.watchresult import (
    WatchOutcome,
    WatchResultReader,
    background_command,
    is_background_launch,
)


def _read_until_finished(reader: WatchResultReader, run_id: str = "r1") -> WatchOutcome:
    """With `nohup ... &` the child creates the result file only after the launching shell exits,
    so NOT_LAUNCHED is also a not-yet-finished state here."""
    import time

    result = reader.read(run_id)
    for _ in range(400):
        if result not in (WatchOutcome.RUNNING, WatchOutcome.NOT_LAUNCHED):
            return result
        time.sleep(0.05)
        result = reader.read(run_id)
    return result


@pytest.fixture
def result_slot(tmp_path):
    return tmp_path / ".watch-out"


@pytest.fixture
def reader(result_slot):
    return WatchResultReader(result_slot)


class TestPathCalculation:
    def test_builds_the_path_from_run_id(self, result_slot, reader) -> None:
        assert reader.path_for("9f3a2b") == result_slot / "9f3a2b.out"

    def test_blank_run_id_is_none_for_path(self, result_slot, reader) -> None:
        assert reader.path_for("") is None


    def test_run_id_with_a_path_separator_is_none(self, result_slot, reader) -> None:
        assert reader.path_for("../etc/passwd") is None
        assert reader.path_for("a/b") is None

    def test_run_id_with_only_a_parent_path_mark_is_none(self, result_slot, reader) -> None:
        assert reader.path_for("..") is None


class TestVerdict:
    def test_blank_run_id_is_unknown(self, result_slot, reader) -> None:
        assert reader.read("") is WatchOutcome.UNKNOWN


    def test_run_id_attempting_path_escape_is_unknown(self, result_slot, reader) -> None:
        assert reader.read("../secret") is WatchOutcome.UNKNOWN

    def test_missing_file_gives_not_launched(self, result_slot, reader) -> None:
        assert reader.read("9f3a2b") is WatchOutcome.NOT_LAUNCHED

    def test_without_marker_it_is_running(self, result_slot, reader) -> None:
        path = reader.path_for("9f3a2b")
        path.parent.mkdir(parents=True)
        path.write_text("아직 실행 중\n")
        assert reader.read("9f3a2b") is WatchOutcome.RUNNING

    def test_marker_value_0_is_succeeded(self, result_slot, reader) -> None:
        path = reader.path_for("9f3a2b")
        path.parent.mkdir(parents=True)
        path.write_text("배포 완료\n__SCA_WATCH_EXIT__=0\n")
        assert reader.read("9f3a2b") is WatchOutcome.SUCCEEDED

    def test_marker_value_nonzero_is_failed(self, result_slot, reader) -> None:
        path = reader.path_for("9f3a2b")
        path.parent.mkdir(parents=True)
        path.write_text("에러 발생\n__SCA_WATCH_EXIT__=1\n")
        assert reader.read("9f3a2b") is WatchOutcome.FAILED

    def test_negative_is_also_seen_as_failed(self, result_slot, reader) -> None:
        path = reader.path_for("9f3a2b")
        path.parent.mkdir(parents=True)
        path.write_text("__SCA_WATCH_EXIT__=-1\n")
        assert reader.read("9f3a2b") is WatchOutcome.FAILED

    def test_marker_appearing_several_times_uses_the_last_value(self, result_slot, reader) -> None:
        """Command output may echo the marker; only the last one is the real exit status."""
        path = reader.path_for("9f3a2b")
        path.parent.mkdir(parents=True)
        path.write_text(
            "echo 로 찍힌 옛 marker: __SCA_WATCH_EXIT__=1\n계속 실행\n__SCA_WATCH_EXIT__=0\n"
        )
        assert reader.read("9f3a2b") is WatchOutcome.SUCCEEDED

    def test_marker_value_not_an_integer_ignores_that_line(self, result_slot, reader) -> None:
        path = reader.path_for("9f3a2b")
        path.parent.mkdir(parents=True)
        path.write_text("__SCA_WATCH_EXIT__=abc\n")
        assert reader.read("9f3a2b") is WatchOutcome.RUNNING

    def test_when_a_valid_marker_follows_an_invalid_marker_it_uses_that(self, result_slot, reader) -> None:
        path = reader.path_for("9f3a2b")
        path.parent.mkdir(parents=True)
        path.write_text("__SCA_WATCH_EXIT__=abc\n__SCA_WATCH_EXIT__=2\n")
        assert reader.read("9f3a2b") is WatchOutcome.FAILED

    def test_does_not_die_even_if_encoding_error_bytes_mixed_in(self, result_slot, reader) -> None:
        path = reader.path_for("9f3a2b")
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\xff\xfe\x00\xff\xff\n__SCA_WATCH_EXIT__=0\n")
        assert reader.read("9f3a2b") is WatchOutcome.SUCCEEDED

    def test_unknown_and_warning_when_no_read_permission(
        self, result_slot, reader, caplog
    ) -> None:
        path = reader.path_for("9f3a2b")
        path.parent.mkdir(parents=True)
        path.write_text("__SCA_WATCH_EXIT__=0\n")
        path.chmod(0o000)
        try:
            with caplog.at_level(logging.WARNING):
                assert reader.read("9f3a2b") is WatchOutcome.UNKNOWN
            assert any(
                record.levelno == logging.WARNING for record in caplog.records
            )
        finally:
            path.chmod(0o644)


class TestBackgroundCommandCreation:
    def test_builds_default_shape(self) -> None:
        result = background_command("echo hi", "9f3a2b", ".watch-out")
        assert result.startswith('mkdir -p ".watch-out"\n')
        assert 'cat > ".watch-out/9f3a2b.sh" <<\'SCA_CMD_EOF\'\necho hi\nSCA_CMD_EOF' in result
        assert 'nohup sh -c \'bash -o pipefail ".watch-out/9f3a2b.sh";' in result
        assert '> ".watch-out/9f3a2b.out" 2>&1 &' in result
        assert "__SCA_WATCH_EXIT__=%s" in result

    def test_result_directory_uses_received_value(self) -> None:
        """A default would silently diverge from the directory the prompt note tells the model to use."""
        result = background_command("echo hi", "9f3a2b", "/tmp/sca-out")
        assert 'mkdir -p "/tmp/sca-out"' in result
        assert '> "/tmp/sca-out/9f3a2b.out" 2>&1 &' in result

    def test_a_single_quote_inside_a_command_is_handled_safely(self, tmp_path) -> None:
        """Inlining the command into `sh -c` breaks its single-quote nesting, so run it through sh."""
        import subprocess

        command = "echo 'it'\\''s broken'"
        result = background_command(command, "9f3a2b", str(tmp_path / ".watch-out")).rstrip(" &\n")
        subprocess.run(result, shell=True, cwd=tmp_path, check=True)
        content = (tmp_path / ".watch-out" / "9f3a2b.out").read_text()
        assert "it's broken" in content
        assert "__SCA_WATCH_EXIT__=0" in content

    def test_marker_remains_even_after_exit(self) -> None:
        """The outer wrapper prints the status even when the script itself calls exit."""
        result = background_command("exit 3", "9f3a2b", ".watch-out")
        assert 'status=$?; printf "\\n__SCA_WATCH_EXIT__=%s\\n" "$status"; exit "$status"' in result

    def test_heredoc_terminator_marker_in_command_is_rejected(self) -> None:
        """That line inside the command would end the heredoc and leak the rest to the shell."""
        import pytest

        with pytest.raises(ValueError):
            background_command("echo a\nSCA_CMD_EOF\nrm -rf /", "9f3a2b", ".watch-out")


class TestNameValidationAlsoAppliesToCommands:
    def test_rejects_name_that_embeds_a_path(self) -> None:
        import pytest

        from slack_cli_agent.reliability.watchresult import background_command

        for bad_name in ("../evil", "a/b", "", ".", ".."):
            with pytest.raises(ValueError):
                background_command("ls", bad_name, ".watch-out")

    def test_a_normal_name_builds_a_command(self) -> None:
        from slack_cli_agent.reliability.watchresult import background_command

        command = background_command("ls", "9f3a2b", ".watch-out")
        assert ".watch-out/9f3a2b.out" in command


class TestMarkerCountedOnlyWhenAloneOnLine:
    def test_line_with_other_chars_in_front_is_ignored(self, tmp_path) -> None:
        from slack_cli_agent.reliability.watchresult import WatchOutcome, WatchResultReader

        slot = tmp_path / ".watch-out"
        slot.mkdir()
        (slot / "r1.out").write_text(
            "작업 중\necho __SCA_WATCH_EXIT__=0\n", encoding="utf-8"
        )

        assert WatchResultReader(tmp_path / ".watch-out").read("r1") is WatchOutcome.RUNNING


class TestMarkerStringMatchesPrompt:
    def test_the_same_marker_is_in_the_prompt_guidance(self) -> None:
        from pathlib import Path

        from slack_cli_agent.reliability.watchresult import MARKER_PREFIX

        body = (
            Path(__file__).resolve().parents[2]
            / "src/slack_cli_agent/assets/prompts/watch_background_note.md"
        ).read_text(encoding="utf-8")
        assert MARKER_PREFIX in body


class TestWasLaunchedVerdict:
    """Whether a background job launched is judged from the result file alone: the shell
    redirection creates it as soon as nohup runs. The script file comes earlier, so
    only that means nohup failed or the model stopped midway. Tag registration
    depends on model cooperation, so it is not evidence.
    """

    def test_result_file_present_means_it_was_launched(self, result_slot, reader) -> None:
        slot = result_slot
        slot.mkdir()
        (slot / "9f3a2b.out").write_text("", encoding="utf-8")
        assert reader.launched("9f3a2b") is True

    def test_only_script_present_means_not_launched(self, result_slot, reader) -> None:
        slot = result_slot
        slot.mkdir()
        (slot / "9f3a2b.sh").write_text("sleep 50\n", encoding="utf-8")
        assert reader.launched("9f3a2b") is False

    def test_nothing_present_means_not_started(self, result_slot, reader) -> None:
        assert reader.launched("9f3a2b") is False

    def test_files_with_other_names_are_not_counted(self, result_slot, reader) -> None:
        slot = result_slot
        slot.mkdir()
        (slot / "다른이름.out").write_text("", encoding="utf-8")
        assert reader.launched("9f3a2b") is False

    def test_a_directory_is_not_a_result_file(self, result_slot, reader) -> None:
        slot = result_slot / "9f3a2b.out"
        slot.mkdir(parents=True)
        assert reader.launched("9f3a2b") is False

    def test_unusable_name_is_false(self, result_slot, reader) -> None:
        assert reader.launched("../evil") is False
        assert reader.launched("") is False


class TestOrphanFileCleanup:
    """When the watch tag never appears or registration fails, the launched job's
    result and script files stay in .watch-out unseen.
    """

    def _file(self, result_slot: Path, name: str, age_sec: float, now: float) -> Path:
        slot = result_slot
        slot.mkdir(exist_ok=True)
        path = slot / name
        path.write_text("내용", encoding="utf-8")
        import os

        os.utime(path, (now - age_sec, now - age_sec))
        return path

    def test_it_deletes_files_past_the_retention_period(self, result_slot, reader) -> None:
        now = 1_700_000_000.0
        stale_item = self._file(result_slot, "낡음.out", 200_000, now)
        erased_count = reader.cleanup(older_than_sec=172_800, now=now)
        assert not stale_item.exists()
        assert erased_count == 1

    def test_keeps_files_within_period(self, result_slot, reader) -> None:
        now = 1_700_000_000.0
        latest_item = self._file(result_slot, "최근.out", 3_600, now)
        assert reader.cleanup(older_than_sec=172_800, now=now) == 0
        assert latest_item.exists()

    def test_also_deletes_script_file(self, result_slot, reader) -> None:
        now = 1_700_000_000.0
        script = self._file(result_slot, "낡음.sh", 200_000, now)
        reader.cleanup(older_than_sec=172_800, now=now)
        assert not script.exists()

    def test_a_missing_directory_does_not_blow_up(self, result_slot, reader) -> None:
        assert reader.cleanup(older_than_sec=172_800, now=1_700_000_000.0) == 0



class TestDistinguishesNeverLaunchedFromRunning:
    """The result file exists only when a background command is launched with nohup.
    A condition watch registered by tag alone has none; treating both as RUNNING
    would leave it unattended.
    """

    def test_missing_file_gives_not_launched(self, result_slot, reader) -> None:
        assert reader.read("9f3a2b") is WatchOutcome.NOT_LAUNCHED

    def test_file_present_but_only_marker_missing_is_running(self, result_slot, reader) -> None:
        path = reader.path_for("9f3a2b")
        path.parent.mkdir(parents=True)
        path.write_text("도는 중\n", encoding="utf-8")
        assert reader.read("9f3a2b") is WatchOutcome.RUNNING


class TestLaunchingAsGuidedLeavesFailureAsFailure:
    """The run line from the guidance note must surface pipe failures; piping each
    check through tail made the exit status tail's.
    """

    NOTE = (
        Path(__file__).resolve().parents[2]
        / "src/slack_cli_agent/assets/prompts/watch_background_note.md"
    )

    def _exec_line(self, run_id: str, out_dir: Path) -> str:
        for line_text in self.NOTE.read_text(encoding="utf-8").splitlines():
            if line_text.strip().startswith("nohup "):
                return (
                    line_text.strip()
                    .replace("<<WATCH_RUN_ID>>", run_id)
                    .replace("<<WATCH_OUT_DIR>>", str(out_dir))
                )
        raise AssertionError("안내문에 실행 줄이 없다")

    def test_the_whole_command_block_runs_with_only_the_placeholder_replaced(self, tmp_path: Path) -> None:
        import textwrap

        placeholder = "여기에 실제 명령을 쓴다"
        body = self.NOTE.read_text(encoding="utf-8")
        intro, rest = body.split("    mkdir -p", 1)
        block, rules = ("    mkdir -p" + rest).split("지킬 것", 1)
        assert "세 줄" not in intro
        assert block.count(placeholder) == 1
        assert f'"{placeholder}" 줄만 바꾼다' in rules
        slot = tmp_path / ".watch-out"
        command = (
            textwrap.dedent(block).replace(placeholder, "echo '확인'")
            .replace("<<WATCH_RUN_ID>>", "r1").replace("<<WATCH_OUT_DIR>>", str(slot))
        )
        assert self._launches(tmp_path, command) is WatchOutcome.SUCCEEDED
        assert "확인" in (slot / "r1.out").read_text(encoding="utf-8")

    def _runs(self, tmp_path: Path, script: str) -> WatchOutcome:
        slot = tmp_path / ".watch-out"
        slot.mkdir()
        (slot / "r1.sh").write_text(script, encoding="utf-8")
        return self._launches(tmp_path, self._exec_line("r1", slot))

    def _launches(self, tmp_path: Path, command: str) -> WatchOutcome:
        import subprocess

        slot = tmp_path / ".watch-out"
        subprocess.run(command, shell=True, cwd=tmp_path, check=True)
        result = _read_until_finished(WatchResultReader(slot))
        if result in (WatchOutcome.RUNNING, WatchOutcome.NOT_LAUNCHED):
            output = slot / "r1.out"
            raise AssertionError(
                f"표식이 안 남았다 : {output.read_text() if output.exists() else '결과 파일 없음'!r}"
            )
        return result

    def test_failure_before_pipe_stays_as_failure(self, tmp_path: Path) -> None:
        result = self._runs(tmp_path, "python3 -c 'import sys; sys.exit(3)' | tail -1\n")
        assert result is WatchOutcome.FAILED, (tmp_path / ".watch-out/r1.out").read_text()

    def test_all_succeeding_is_recorded_as_success(self, tmp_path: Path) -> None:
        result = self._runs(tmp_path, "echo 확인 | tail -1\n")
        assert result is WatchOutcome.SUCCEEDED

    def test_guidance_explains_how_to_chain_several_checks(self) -> None:
        body = self.NOTE.read_text(encoding="utf-8")
        assert "status=$((status" in body or "|| status=1" in body


class TestResultsGatherInBotStateDirectory:
    """Result files must not land in the working directory. One absolute location makes
    them independent of workdir, and the per-request run_id keeps them apart.
    """

    def test_path_is_independent_of_workdir(self, tmp_path: Path) -> None:
        reader = WatchResultReader(tmp_path / "watch-out")
        assert reader.path_for("9f3a2b") == tmp_path / "watch-out" / "9f3a2b.out"

    def test_run_id_that_is_a_path_fragment_is_rejected(self, tmp_path: Path) -> None:
        reader = WatchResultReader(tmp_path / "watch-out")
        assert reader.path_for("../밖") is None

    def test_cleanup_also_looks_at_one_directory_only(self, tmp_path: Path) -> None:
        slot = tmp_path / "watch-out"
        slot.mkdir()
        (slot / "old.out").write_text("x", encoding="utf-8")
        import os
        os.utime(slot / "old.out", (0, 0))
        reader = WatchResultReader(slot)
        assert reader.cleanup(older_than_sec=60) == 1

    def test_creates_directory_at_startup(self, tmp_path: Path) -> None:
        slot = tmp_path / "watch-out"
        WatchResultReader(slot).ensure_dir()
        assert slot.is_dir()


class TestGuidanceAndCodePointToSameLocation:
    """The note sets where the model writes and the reader where it reads; a mismatch
    silently drops watch registration.
    """

    NOTE = (
        Path(__file__).resolve().parents[2]
        / "src/slack_cli_agent/assets/prompts/watch_background_note.md"
    )

    def test_guidance_text_has_directory_slot(self) -> None:
        body = self.NOTE.read_text(encoding="utf-8")
        assert "<<WATCH_OUT_DIR>>" in body

    def test_no_baked_in_path_remains_in_guidance_text(self) -> None:
        assert ".watch-out" not in self.NOTE.read_text(encoding="utf-8")

    def test_substituted_result_equals_the_path_the_reader_reads(self, tmp_path: Path) -> None:
        reader = WatchResultReader(tmp_path / "watch-out")
        body = (
            self.NOTE.read_text(encoding="utf-8")
            .replace("<<WATCH_OUT_DIR>>", str(reader.result_dir))
            .replace("<<WATCH_RUN_ID>>", "r1")
        )
        assert str(reader.path_for("r1")) in body

    def test_the_command_builder_also_uses_the_same_slot(self, tmp_path: Path) -> None:
        reader = WatchResultReader(tmp_path / "watch-out")
        command = background_command("echo hi", "r1", str(reader.result_dir))
        assert str(reader.path_for("r1")) in command


class TestPathWithSpacesStaysInSameLocation:
    """The state directory sits under home, so the username may contain spaces. An
    unquoted substitution in the note splits arguments and writes to the wrong place
    while the reader looks at the right one.
    """

    NOTE = (
        Path(__file__).resolve().parents[2]
        / "src/slack_cli_agent/assets/prompts/watch_background_note.md"
    )

    def _exec_line(self, run_id: str, out_dir: Path) -> str:
        for line_text in self.NOTE.read_text(encoding="utf-8").splitlines():
            if line_text.strip().startswith("nohup "):
                return (
                    line_text.strip()
                    .replace("<<WATCH_RUN_ID>>", run_id)
                    .replace("<<WATCH_OUT_DIR>>", str(out_dir))
                )
        raise AssertionError("안내문에 실행 줄이 없다")

    def _waits(self, reader: WatchResultReader) -> WatchOutcome:
        return _read_until_finished(reader)

    def test_launching_as_guidance_text_says_leaves_result_in_place(self, tmp_path: Path) -> None:
        import subprocess

        slot = tmp_path / "example user" / "watch-out"
        slot.mkdir(parents=True)
        (slot / "r1.sh").write_text("echo 확인\n", encoding="utf-8")
        subprocess.run(self._exec_line("r1", slot), shell=True, cwd=tmp_path, check=True)
        assert self._waits(WatchResultReader(slot)) is WatchOutcome.SUCCEEDED

    def test_the_command_builder_also_tolerates_whitespace(self, tmp_path: Path) -> None:
        import subprocess

        slot = tmp_path / "example user" / "watch-out"
        command = background_command("echo 확인", "r1", str(slot))
        subprocess.run(command, shell=True, cwd=tmp_path, check=True)
        assert self._waits(WatchResultReader(slot)) is WatchOutcome.SUCCEEDED


class TestGeneratorAndGuidanceUseSameInvocationForm:
    """Fixing only one of generator and note makes the model's form and the code's form
    diverge.
    """

    NOTE = (
        Path(__file__).resolve().parents[2]
        / "src/slack_cli_agent/assets/prompts/watch_background_note.md"
    )

    def test_generator_also_raises_pipe_failure(self) -> None:
        body = self.NOTE.read_text(encoding="utf-8")
        assert "pipefail" in body
        assert "pipefail" in background_command("echo hi", "r1", "/tmp/o")

    def test_failure_before_pipe_stays_as_failure_in_generator_command_too(self, tmp_path: Path) -> None:
        import subprocess

        slot = tmp_path / "watch-out"
        command = background_command("python3 -c 'import sys; sys.exit(3)' | tail -1", "r1", str(slot))
        subprocess.run(command, shell=True, cwd=tmp_path, check=True)
        assert _read_until_finished(WatchResultReader(slot)) is WatchOutcome.FAILED


class TestHiddenFilesNotCountedAsUnfamiliar:
    """A .DS_Store warning on every sweep would stop warnings being read as signals."""

    def test_ds_store_gives_no_warning(self, tmp_path: Path, caplog: Any) -> None:
        slot = tmp_path / "watch-out"
        slot.mkdir()
        (slot / ".DS_Store").write_bytes(b"x")
        with caplog.at_level(logging.WARNING):
            WatchResultReader(slot).cleanup(older_than_sec=60)
        assert "결과 파일이 아닌 것" not in caplog.text

    def test_an_unfamiliar_regular_file_is_warned_about_as_is(self, tmp_path: Path, caplog: Any) -> None:
        slot = tmp_path / "watch-out"
        slot.mkdir()
        (slot / "메모.txt").write_text("x", encoding="utf-8")
        with caplog.at_level(logging.WARNING):
            WatchResultReader(slot).cleanup(older_than_sec=60)
        assert "결과 파일이 아닌 것" in caplog.text


class TestIsBackgroundLaunch:
    BLOCK = background_command("sleep 300\nscripts/check | tail -5", "r1", "/s/watch-out")

    @pytest.mark.parametrize("tail", [
        "", "sleep 5; cat /s/watch-out/r1.out", 'sleep 2\ncat "/s/watch-out/r1.out"', "cat /s/watch-out/r1.out",
    ])
    def test_the_block_with_a_short_look_at_its_result(self, tail: str) -> None:
        assert is_background_launch(self.BLOCK + tail)

    def test_the_block_the_prompt_note_shows(self) -> None:
        note = resources.files("slack_cli_agent") / "assets/prompts/watch_background_note.md"
        block = note.read_text(encoding="utf-8").split("\n\n")[1]
        shown = textwrap.dedent(block).replace("<<WATCH_OUT_DIR>>", "/s/watch-out").replace("<<WATCH_RUN_ID>>", "r1")
        assert is_background_launch(shown)

    @pytest.mark.parametrize("command", [
        "uv run pytest -q",
        "uv run pytest -q\n" + BLOCK,
        BLOCK + "uv run pytest -q",
        BLOCK + "wait",
        BLOCK + "sleep 60; cat /s/watch-out/r1.out",
        BLOCK + "cat /s/watch-out/other.out",
        BLOCK + "cat /s/watch-out/r1.out; uv run pytest -q",
        BLOCK.rstrip().removesuffix("&"),
        BLOCK.rstrip() + "& uv run pytest -q",
        BLOCK.replace("sleep 300", "echo a\nSCA_CMD_EOF\nuv run pytest -q"),
        BLOCK.replace("/s/watch-out", "/s/$(uv run pytest -q)"),
    ])
    def test_anything_that_could_hold_the_turn_is_not(self, command: str) -> None:
        assert not is_background_launch(command)
