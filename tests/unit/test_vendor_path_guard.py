from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from slack_cli_agent.engine.environment import (
    RIPGREP_CONFIG_FILE,
    ClaudeEnvironmentPolicy,
    CodexEnvironmentPolicy,
    GeminiEnvironmentPolicy,
)
from slack_cli_agent.guard.pretool.vendor_path_guard import (
    ACCOUNT_HOME,
    MARKER,
    REASON,
    VENDOR_SEGMENTS,
    bash_hit,
    decide,
    deny_reason,
    recursive_hit,
    rewrite_for,
    tool_hit,
    vendored,
)


@pytest.fixture(autouse=True)
def _no_regrep_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run inside a bot turn, RIPGREP_CONFIG_PATH would be set and change the rg decision. Tests assume no config."""
    monkeypatch.delenv("RIPGREP_CONFIG_PATH", raising=False)


def _dependency_tree(root: Path) -> Path:
    site = root / "venv" / "lib" / "python3.14" / "site-packages"
    site.mkdir(parents=True)
    (site / "x.py").write_text("combine\n")
    return site


class TestPathJudgment:
    def test_package_source_inside_the_virtualenv_is_caught(self) -> None:
        sample_path = "/Users/example/.rei/venv/lib/python3.14/site-packages/pip/_vendor/pygments/unistring.py"
        assert vendored(sample_path) == "venv"

    def test_sees_dependency_directory_names(self) -> None:
        assert vendored("/p/.venv/lib/x.py") == ".venv"
        assert vendored("/p/node_modules/react/index.js") == "node_modules"
        assert vendored("/p/.tox/py314/log.txt") == ".tox"
        assert vendored("/usr/lib/python3/dist-packages/x.py") == "dist-packages"
        assert vendored("~/x/site-packages/y.py") == "site-packages"

    def test_executable_file_passes(self) -> None:
        """Using the virtual environment is different from reading inside it."""
        assert vendored("/p/.venv/bin/python") is None
        assert vendored("/p/venv/bin/activate") is None
        assert vendored("/p/venv/Scripts/python.exe") is None

    def test_a_repository_path_passes(self) -> None:
        assert vendored("src/slack_cli_agent/engine/claude.py") is None
        assert vendored("/p/venv-tools/run.py") is None
        assert vendored("/p/environments/venvless.py") is None


class TestBashCommand:
    def test_a_file_write_followed_by_a_package_name_listing_passes(self, tmp_path: Path) -> None:
        modules = tmp_path / "node_modules"
        modules.mkdir()
        command = f"cat > {tmp_path}/job.py <<'E'\nprint(1)\nE\nls -d {modules}/playwright* 2>/dev/null"
        assert bash_hit(command, str(tmp_path)) is None

    def test_command_opening_dependency_copy_is_caught(self, tmp_path: Path) -> None:
        site = _dependency_tree(tmp_path)
        (tmp_path / "node_modules").mkdir()
        assert bash_hit(f"cp {site}/x.py /tmp/x") == "venv"
        assert bash_hit(f"grep -rn combine {tmp_path}/venv/lib") == "venv"
        assert bash_hit(f"ls -R {tmp_path}/node_modules") == "node_modules"

    @pytest.mark.parametrize("flags", ["-Rc", "-cR", "-c -R", "-R -c"])
    def test_a_clone_of_the_dependency_folder_passes_on_macos(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: str,
    ) -> None:
        monkeypatch.setattr("sys.platform", "darwin")
        modules = tmp_path / "old" / "node_modules"
        modules.mkdir(parents=True)
        command = f"python3 patch.py && cp {flags} {modules} node_modules && npm test"
        assert bash_hit(command, str(tmp_path)) is None
        assert bash_hit(f"{command}; grep -rn x {modules}", str(tmp_path)) == "node_modules"

    def test_a_copy_that_is_not_a_clone_is_caught(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        modules = tmp_path / "old" / "node_modules"
        modules.mkdir(parents=True)
        monkeypatch.setattr("sys.platform", "darwin")
        assert bash_hit(f"cp -R {modules} node_modules", str(tmp_path)) == "node_modules"
        assert bash_hit(f"tar -c {modules}", str(tmp_path)) == "node_modules"
        monkeypatch.setattr("sys.platform", "linux")
        assert bash_hit(f"cp -Rc {modules} node_modules", str(tmp_path)) == "node_modules"

    def test_passes_by_pointing_venv_folder_with_environment_variable(self, tmp_path: Path) -> None:
        _dependency_tree(tmp_path)
        env_dir = f"{tmp_path}/venv"
        assert bash_hit(f"UV_PROJECT_ENVIRONMENT={env_dir} uv run --no-sync mypy src") is None
        assert bash_hit(f"export VIRTUAL_ENV={env_dir}/; uv run pytest") is None
        # # Still blocked when the value is a file in a folder or a command argument scans the folder
        assert bash_hit(f"X={env_dir}/lib ls -R {env_dir}/lib") == "venv"
        assert bash_hit(f"UV_PROJECT_ENVIRONMENT={env_dir} grep -rn x {env_dir}") == "venv"

    def test_merely_writing_a_venv_path_string_in_another_file_passes(self, tmp_path: Path) -> None:
        """A command that uses sed to put an environment variable line into another script file is not a read."""
        _dependency_tree(tmp_path)
        env_dir = f"{tmp_path}/venv"
        line = f"export UV_PROJECT_ENVIRONMENT={env_dir}"
        assert bash_hit(f"sed -i '' '1a\\\n{line}\n' /tmp/job.sh") is None
        assert bash_hit(f"sed -i -e 's|X|{env_dir}|' /tmp/job.sh") is None
        assert bash_hit(f"echo '{line}' >> /tmp/job.sh") is None
        assert bash_hit(f"printf '%s\\n' '{line}' | tee -a /tmp/job.sh") is None
        # # Still blocked when echo lists via a glob
        assert bash_hit(f"echo {env_dir}/lib/*") == "venv"

    def test_nonexistent_path_literal_passes(self, tmp_path: Path) -> None:
        assert bash_hit("python scan.py --pattern '/venv/'") is None
        assert bash_hit("python scan.py /venv/lib/x.py") is None
        assert bash_hit(f"cat {tmp_path}/nothing/venv/lib/x.py") is None

    def test_nonexistent_relative_path_passes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        assert bash_hit("cp venv/lib/x.py /tmp/x") is None
        (tmp_path / "venv").mkdir()
        assert bash_hit("cp venv/lib/x.py /tmp/x") == "venv"

    def test_virtualenv_execution_passes(self) -> None:
        assert bash_hit(".venv/bin/python -m pytest tests/unit -q") is None
        assert bash_hit("source /p/venv/bin/activate && python x.py") is None

    def test_an_exclusion_argument_passes(self) -> None:
        """If an argument that narrows the search is blocked, the rule works backwards."""
        assert bash_hit("grep -rn x . --exclude-dir=node_modules") is None
        assert bash_hit("rg x --glob '!**/.venv/**' src") is None

    def test_command_not_reading_inside_passes(self, tmp_path: Path) -> None:
        venv = tmp_path / ".venv"
        venv.mkdir()
        assert bash_hit(
            f"cd {tmp_path} && ln -s {venv} .venv-link && "
            "PYTHONPATH=src .venv-link/bin/python -m pytest -q tests/unit; rm .venv-link"
        ) is None
        assert bash_hit(f"readlink {venv}") is None
        assert bash_hit(f"stat {venv}") is None
        assert bash_hit(f"test -d {venv} && echo ok") is None

    def test_a_read_on_the_same_line_as_a_link_is_still_caught(self, tmp_path: Path) -> None:
        site = _dependency_tree(tmp_path)
        assert bash_hit(f"ln -s {tmp_path}/venv v && cp {site}/x.py /tmp/x") == "venv"

    def test_command_naming_only_dependency_passes(self) -> None:
        assert bash_hit("python -m pip show pygments") is None
        assert bash_hit("echo venv") is None


class TestToolCall:
    def test_reading_and_search_tools_share_same_standard(self) -> None:
        assert tool_hit("Read", {"file_path": "/p/venv/lib/python3.14/site-packages/x.py"}) is None
        assert tool_hit("Grep", {"pattern": "combine", "path": "/p/.venv/lib"}) == ".venv"
        assert tool_hit("Glob", {"pattern": "**/*.py", "path": "/p/node_modules"}) == "node_modules"
        assert tool_hit("NotebookEdit", {"notebook_path": "/p/venv/share/x.ipynb"}) == "venv"

    def test_a_repository_file_call_passes(self) -> None:
        assert tool_hit("Read", {"file_path": "/p/src/x.py"}) is None
        assert tool_hit("Grep", {"pattern": "venv", "path": "/p/src"}) is None


class TestVerdictAndPhrasing:
    def test_does_not_judge_on_an_off_turn(self) -> None:
        data = {"tool_name": "Grep", "tool_input": {"pattern": "x", "path": "/p/venv/lib"}}
        assert decide(data, env={}) == "venv"
        assert decide(data, env={"VENDOR_PATH_GUARD": "0"}) is None
        assert decide(data, env={"VENDOR_PATH_GUARD": "off"}) is None

    def test_passes_when_no_input(self) -> None:
        assert decide({"tool_name": "Read"}, env={}) is None
        assert decide({"tool_name": "Bash", "tool_input": {}}, env={}) is None

    def test_rejection_phrase_starts_with_marker(self) -> None:
        assert REASON.format(where="venv").startswith(MARKER)

    def test_rejection_phrase_also_states_what_it_does_not_block(self) -> None:
        """A person must be able to tell from the notice alone whether the blocked call was one that is allowed."""
        phrase = REASON.format(where=".venv")
        assert "설치된 라이브러리 폴더" in phrase
        assert "ln -s" in phrase
        assert "pip show" not in phrase

    def test_rejection_phrase_points_to_package_location_query(self) -> None:
        assert "__file__" in REASON.format(where="venv")


class TestRecursiveSearch:
    def test_recursive_search_of_parent_directory_is_caught(self, tmp_path: Path) -> None:
        _dependency_tree(tmp_path)
        for command in (
            f"grep -rn 패턴 {tmp_path}/",
            f"grep -R x {tmp_path}",
            f"grep --recursive x {tmp_path}",
            f"rg x {tmp_path}",
            f"find {tmp_path} -name '*.py'",
            f"ls -lR {tmp_path}",
            f"du -h -d 2 {tmp_path}",
            f"tree {tmp_path}",
            f"cd /tmp && ag x {tmp_path}",
        ):
            hit = recursive_hit(command)
            assert hit is not None, command
            assert hit[1] == str(tmp_path / "venv")

    def test_du_summary_over_a_tree_holding_dependencies_passes(self, tmp_path: Path) -> None:
        site = _dependency_tree(tmp_path)
        (site / "nested" / "node_modules").mkdir(parents=True)
        for command in (f"du -sh {tmp_path}", f"du -s -k {tmp_path}", f"du -sh {site}"):
            assert recursive_hit(command) is None, command
            assert deny_reason({"tool_name": "Bash", "tool_input": {"command": command}}) is None, command

    def test_also_checks_grandchild_dependency(self, tmp_path: Path) -> None:
        (tmp_path / "proj" / ".venv").mkdir(parents=True)
        hit = recursive_hit(f"rg x {tmp_path}")
        assert hit == (str(tmp_path), str(tmp_path / "proj" / ".venv"))

    def test_rejection_reason_has_location_and_excluded_argument_example(self, tmp_path: Path) -> None:
        _dependency_tree(tmp_path)
        data = {"tool_name": "Bash", "tool_input": {"command": f"grep -rn x {tmp_path}"}}
        reason = deny_reason(data, env={})
        assert reason is not None
        assert reason.startswith(MARKER)
        assert str(tmp_path / "venv") in reason
        assert "--exclude-dir=venv" in reason
        assert "--glob='!**/site-packages/**'" in reason
        assert reason != REASON.format(where="venv")
        assert decide(data, env={}) == str(tmp_path / "venv")

    def test_it_passes_when_there_is_an_exclusion_argument(self, tmp_path: Path) -> None:
        _dependency_tree(tmp_path)
        for command in (
            f"grep -rn x {tmp_path} --exclude-dir=venv",
            f"rg x {tmp_path} --glob='!**/venv/**'",
            f"rg x {tmp_path} -g '!venv'",
            f"find {tmp_path} -name venv -prune -o -name '*.py' -print",
            f"find {tmp_path} -not -path '*/venv/*'",
            f"rg x {tmp_path} --ignore-file ig",
        ):
            assert recursive_hit(command) is None, command

    def test_passes_when_not_recursive_or_no_dependency(self, tmp_path: Path) -> None:
        _dependency_tree(tmp_path)
        assert recursive_hit(f"grep -n x {tmp_path}/a.txt") is None
        assert recursive_hit(f"ls {tmp_path}") is None
        assert recursive_hit(f"cat {tmp_path}/a.txt | grep -r x") is None
        (tmp_path / "other").mkdir()
        assert recursive_hit(f"grep -rn x {tmp_path / 'other'}") is None
        assert recursive_hit(f"grep -rn x {tmp_path / 'missing'}") is None

    def test_subdirectory_beyond_search_upper_bound_is_not_scanned(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("slack_cli_agent.guard.pretool.vendor_path_guard.MAX_SUBDIRS", 30)
        for i in range(40):
            (tmp_path / f"d{i:02d}").mkdir()
        (tmp_path / "d39" / "venv").mkdir()
        assert recursive_hit(f"rg x {tmp_path}") is None
        (tmp_path / "d00" / "venv").mkdir()
        assert recursive_hit(f"rg x {tmp_path}") is not None

    def test_read_error_is_seen_as_pass(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _dependency_tree(tmp_path)

        def failure(path: object) -> object:
            raise PermissionError("denied")

        monkeypatch.setattr("os.scandir", failure)
        assert recursive_hit(f"rg x {tmp_path}") is None

    def test_passes_on_an_off_turn(self, tmp_path: Path) -> None:
        _dependency_tree(tmp_path)
        data = {"tool_name": "Bash", "tool_input": {"command": f"rg x {tmp_path}"}}
        assert deny_reason(data, env={"VENDOR_PATH_GUARD": "0"}) is None


class TestFalsePositive:
    def test_dot_after_cd_is_cd_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Even if the session directory holds a dependency tree, this scans the place moved to with cd."""
        session = tmp_path / "session"
        _dependency_tree(session)
        elsewhere = tmp_path / "other"
        (elsewhere / "src").mkdir(parents=True)
        monkeypatch.chdir(session)
        command = f"cd {elsewhere} && grep -rn 패턴 ."
        assert recursive_hit(command) is None
        data = {"tool_name": "Bash", "cwd": str(session), "tool_input": {"command": command}}
        assert deny_reason(data, env={}) is None

    def test_caught_when_cd_location_has_dependencies(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        session = tmp_path / "session"
        session.mkdir()
        target = tmp_path / "target"
        _dependency_tree(target)
        monkeypatch.chdir(session)
        hit = recursive_hit(f"cd {target} && grep -rn 패턴 .")
        assert hit is not None
        assert hit[1] == str(target / "venv")
        hit = recursive_hit("grep -rn 패턴 .", cwd=str(target))
        assert hit is not None

    def test_relative_path_after_cd_is_relative_to_cd_location(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = tmp_path / "session"
        (session / "venv").mkdir(parents=True)
        elsewhere = tmp_path / "other"
        elsewhere.mkdir()
        monkeypatch.chdir(session)
        assert bash_hit("cp venv/lib/x.py /tmp/x") == "venv"
        assert bash_hit(f"cd {elsewhere} && cp venv/lib/x.py /tmp/x") is None

    def test_command_in_heredoc_body_is_not_execution(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _dependency_tree(tmp_path)
        monkeypatch.chdir(tmp_path)
        for command in (
            f"cat > {tmp_path}/run.sh <<'EOF'\n#!/bin/sh\ngrep -r 패턴 .\nEOF\nchmod +x {tmp_path}/run.sh",
            f"cat > {tmp_path}/run.sh << EOF\ncd /x && grep -rn 패턴 .\nEOF",
            f"cat <<-EOF > {tmp_path}/run.sh\n\tgrep -r 패턴 .\n\tEOF",
            f"python3 - <<'PY'\nprint('grep -r . {tmp_path}/venv/lib/x.py')\nPY",
        ):
            assert recursive_hit(command) is None, command
            assert bash_hit(command) is None, command
            data = {"tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": command}}
            assert deny_reason(data, env={}) is None, command

    def test_real_command_after_heredoc_is_inspected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _dependency_tree(tmp_path)
        monkeypatch.chdir(tmp_path)
        command = f"cat > {tmp_path}/run.sh <<'EOF'\necho hi\nEOF\ngrep -rn 패턴 ."
        assert recursive_hit(command) is not None

    def test_command_text_inside_quotation_marks_is_not_execution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _dependency_tree(tmp_path)
        monkeypatch.chdir(tmp_path)
        assert recursive_hit(f"printf '%s\\n' 'grep -r 패턴 .' > {tmp_path}/run.sh") is None
        assert recursive_hit(f"echo \"grep -r 패턴 . | head\" > {tmp_path}/run.sh") is None


class TestBroadRootsNotRead:
    @pytest.mark.parametrize("root", ["/", "/Users", "/Volumes", "/net", ACCOUNT_HOME, "/System/Volumes/Data"])
    def test_disk_root_and_home_are_not_listed(self, root: str, monkeypatch: pytest.MonkeyPatch) -> None:
        """/net and /home are automounts so listing them hangs; under home it raises a permission prompt."""
        read_place: list[str] = []

        def record(path: object) -> object:
            read_place.append(str(path))
            raise PermissionError("denied")

        monkeypatch.setattr("os.scandir", record)
        assert recursive_hit(f"grep -rn x {root}") is None
        assert recursive_hit("grep -rn x .", cwd=root) is None
        assert root not in read_place

    def test_nothing_is_read_under_protected_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        read_place: list[str] = []

        def record(path: object) -> object:
            read_place.append(str(path))
            raise PermissionError("denied")

        monkeypatch.setattr("os.scandir", record)
        for sample_path in ("Documents/proj", "Library/Application Support", "Desktop"):
            assert recursive_hit(f"rg x '{ACCOUNT_HOME}/{sample_path}'") is None
        protection = tuple(f"{ACCOUNT_HOME}/{name}" for name in ("Library", "Documents", "Desktop"))
        assert not [p for p in read_place if p.startswith(protection)]

    def test_dot_after_cd_root_also_not_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        read_place: list[str] = []

        def scandir(path: Any) -> Iterator[Any]:
            read_place.append(str(path))
            return iter(())

        monkeypatch.setattr("os.scandir", scandir)
        assert recursive_hit("cd / && grep -rn x .") is None
        assert "/" not in read_place


class TestRipgrepSettings:
    def test_config_file_excludes_every_dependency_name(self) -> None:
        line_text = [x for x in RIPGREP_CONFIG_FILE.read_text().splitlines() if x and not x.startswith("#")]
        assert {f"--glob=!**/{name}/**" for name in VENDOR_SEGMENTS if name != "site-python"} <= set(line_text)

    def test_all_three_engines_put_in_path(self) -> None:
        for policy in (
            ClaudeEnvironmentPolicy(profile_name="봇A"),
            GeminiEnvironmentPolicy(profile_name="봇A"),
            CodexEnvironmentPolicy(profile_name="봇A"),
        ):
            env = policy.build({"PATH": "/bin"})
            assert env["RIPGREP_CONFIG_PATH"] == str(RIPGREP_CONFIG_FILE)
            assert Path(env["RIPGREP_CONFIG_PATH"]).is_absolute()

    def test_missing_file_is_not_included(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("slack_cli_agent.engine.environment.RIPGREP_CONFIG_FILE", tmp_path / "none")
        env = ClaudeEnvironmentPolicy(profile_name="봇A").build({"PATH": "/bin"})
        assert "RIPGREP_CONFIG_PATH" not in env


class TestRecursiveGrepAutoExclusion:
    def _tree(self, tmp_path: Path) -> Path:
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "a.py").write_text("combine\n")
        _dependency_tree(tmp_path)
        return tmp_path

    def test_recursive_grep_passes_with_exclusion_argument(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard import hookkit
        from slack_cli_agent.guard.pretool.vendor_path_guard import GREP_EXCLUDES, check

        root = self._tree(tmp_path)
        command = f'cd {root} && grep -rn "combine" --include=*.py . | head -8'
        call_input = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(root)}
        result = check(hookkit.Call(call_input, env={}))
        assert result is not None and not result.deny
        assert result.updated_input is not None
        new_command = result.updated_input["command"]
        assert f"grep {GREP_EXCLUDES} -rn" in new_command
        assert new_command.endswith("| head -8")

    def test_command_excluded_automatically_makes_no_copy(self, tmp_path: Path) -> None:
        import subprocess

        from slack_cli_agent.guard.pretool.vendor_path_guard import grep_rewrite

        root = self._tree(tmp_path)
        new_command = grep_rewrite(f"grep -rn combine {root}", str(root), env={})
        assert new_command is not None
        out = subprocess.run(new_command, shell=True, capture_output=True, text=True).stdout
        assert "src/a.py" in out
        assert "site-packages" not in out

    def test_still_rejects_when_dependency_path_is_named_directly(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard import hookkit
        from slack_cli_agent.guard.pretool.vendor_path_guard import check

        root = self._tree(tmp_path)
        command = f"grep -rn combine {root}/venv/lib"
        call_input = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(root)}
        result = check(hookkit.Call(call_input, env={}))
        assert result is not None and result.deny

    def test_find_passed_with_exclusion_bundle_attached(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard import hookkit
        from slack_cli_agent.guard.pretool.vendor_path_guard import FIND_PRUNE, check

        root = self._tree(tmp_path)
        input_data = {"tool_name": "Bash", "tool_input": {"command": f"find {root} -name x"}, "cwd": str(root)}
        result = check(hookkit.Call(input_data, env={}))
        assert result is not None and not result.deny
        assert result.updated_input == {"command": f"find {root} {FIND_PRUNE} -name x"}

    def test_previously_rejected_command_shape_also_passes(self, tmp_path: Path) -> None:
        """Inside command substitution, two start directories, quoted patterns, redirection."""
        from slack_cli_agent.guard import hookkit
        from slack_cli_agent.guard.pretool.vendor_path_guard import FIND_PRUNE, check

        root = self._tree(tmp_path)
        other = tmp_path / "src"
        command = f"T=$(find {root} {other} -name 'a.py' 2>/dev/null | head -1); echo $T"
        call_input = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(root)}
        result = check(hookkit.Call(call_input, env={}))
        assert result is not None and not result.deny and result.updated_input is not None
        assert f"find {root} {other} {FIND_PRUNE} -name 'a.py' 2>/dev/null |" in result.updated_input["command"]

    @pytest.mark.parametrize(
        "expression",
        ["", "-name '*.py'", "-type f", "-maxdepth 5 -name '*.py' -o -name '*.txt'", "-name '*.py' -print"],
    )
    def test_a_rewritten_find_does_not_produce_a_copy(self, tmp_path: Path, expression: str) -> None:
        import subprocess

        from slack_cli_agent.guard.pretool.vendor_path_guard import grep_rewrite

        root = self._tree(tmp_path)
        original = f"find {root} {expression}".rstrip()
        new_command = grep_rewrite(original, str(root), env={})
        assert new_command is not None
        run = subprocess.run(new_command, shell=True, capture_output=True, text=True)
        assert run.returncode == 0, run.stderr
        assert "src/a.py" in run.stdout
        assert "site-packages" not in run.stdout
        assert not [line for line in run.stdout.splitlines() if "/venv/" in line]

    @pytest.mark.parametrize("expression", ["-name x -delete", "-depth -name x"])
    def test_depth_first_find_is_still_rejected(self, tmp_path: Path, expression: str) -> None:
        from slack_cli_agent.guard import hookkit
        from slack_cli_agent.guard.pretool.vendor_path_guard import check

        root = self._tree(tmp_path)
        input_data = {"tool_name": "Bash", "tool_input": {"command": f"find {root} {expression}"}, "cwd": str(root)}
        result = check(hookkit.Call(input_data, env={}))
        assert result is not None and result.deny

    def test_find_naming_dependency_path_directly_rejected(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard import hookkit
        from slack_cli_agent.guard.pretool.vendor_path_guard import check

        root = self._tree(tmp_path)
        input_data = {"tool_name": "Bash", "tool_input": {"command": f"find {root}/venv -name x"}, "cwd": str(root)}
        result = check(hookkit.Call(input_data, env={}))
        assert result is not None and result.deny


class TestRipgrepConfig:
    def test_rg_with_config_applied_passes(self, tmp_path: Path) -> None:
        _dependency_tree(tmp_path)
        env = {"RIPGREP_CONFIG_PATH": str(RIPGREP_CONFIG_FILE)}
        assert recursive_hit(f"rg combine {tmp_path}", env=env) is None

    def test_rg_with_config_off_is_caught(self, tmp_path: Path) -> None:
        _dependency_tree(tmp_path)
        env = {"RIPGREP_CONFIG_PATH": str(RIPGREP_CONFIG_FILE)}
        assert recursive_hit(f"rg --no-config combine {tmp_path}", env=env) is not None

    def test_rg_is_caught_without_config(self, tmp_path: Path) -> None:
        _dependency_tree(tmp_path)
        assert recursive_hit(f"rg combine {tmp_path}", env={}) is not None


class TestRecursiveGrepNestedRepository:
    def _tree(self, tmp_path: Path) -> Path:
        package = tmp_path / "build" / "app" / "node_modules" / "pkg"
        package.mkdir(parents=True)
        (package / "index.js").write_text("planner\n")
        (tmp_path / "test").mkdir()
        (tmp_path / "test" / "planner.py").write_text("planner\n")
        return tmp_path

    def test_unrelated_exclusion_does_not_leave_dependencies_in_the_walk(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard.pretool.vendor_path_guard import GREP_EXCLUDES

        root = self._tree(tmp_path)
        command = "ls -laR . | head -5; grep -rIl -i planner . --exclude-dir=.git | head -40"
        data = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(root)}
        fixed = rewrite_for(data, env={})
        assert fixed is not None
        assert fixed["command"] == command.replace("grep -rIl", f"grep {GREP_EXCLUDES} -rIl")

    @pytest.mark.parametrize(
        "exclusion",
        [
            "--exclude-dir=node_modules",
            "--exclude-dir node_modules",
            "--exclude-dir={.git,node_modules}",
            "--exclude-dir='*modules'",
        ],
    )
    def test_grep_that_already_excludes_dependencies_is_left_as_written(
        self, tmp_path: Path, exclusion: str,
    ) -> None:
        root = self._tree(tmp_path)
        assert recursive_hit(f"grep -rn planner . {exclusion}", str(root), env={}) is None

    def test_dependencies_late_in_a_wide_folder_are_still_excluded(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard.pretool.vendor_path_guard import GREP_EXCLUDES

        for index in range(250):
            (tmp_path / f"task-{index:03}").mkdir()
        (tmp_path / "task-249" / "node_modules").mkdir()
        command = f"grep -l planner {tmp_path} -r --include=*.py"
        data = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path)}

        fixed = rewrite_for(data, env={})

        assert fixed is not None
        assert fixed["command"] == command.replace("grep -l", f"grep {GREP_EXCLUDES} -l")

    def test_dependencies_under_a_hidden_folder_are_still_caught(self, tmp_path: Path) -> None:
        (tmp_path / ".tools" / "node_modules").mkdir(parents=True)
        assert recursive_hit("rg planner .", str(tmp_path), env={}) is not None

    @pytest.mark.parametrize("command", ["ls -laR .", "tree .", "rg planner ."])
    def test_third_level_dependencies_do_not_deny_tools_that_cannot_be_rewritten(
        self, tmp_path: Path, command: str,
    ) -> None:
        root = self._tree(tmp_path)
        assert recursive_hit(command, str(root), env={}) is None


class TestRelaxationCaseTable:
    """(command, whether denied). {V} is the virtual environment's site-packages, {R} the repository holding .venv."""

    allowance = (
        "ls {V}",
        "ls -la {V}",
        "cat {V}/x.py",
        "head -n 5 {V}/x.py",
        "tail {V}/x.py",
        "wc -l {V}/x.py",
        "file {V}/x.py",
        "du -s {V}",
        "ls -d {V}/comb*",
        "ls -1d {V}/* 2>/dev/null",
        "ls {V} | grep -i combine",
        "grep combine {V}/x.py",
        "sed -n 1,5p {V}/x.py",
        "awk 'NR==1' {V}/x.py",
        "ls {V} | grep -v .venv/",
        "cd {R} && grep -rn x --include=* . | grep -v .venv/ | head",
        "cd {R} && grep -rn x --include=* . | grep -v node_modules | head",
        "grep -rn x . | grep -v {R}/.venv | head",
    )
    rejection = (
        "ls -R {V}",
        "ls -lR {V}",
        "cat {V}/*.py",
        "ls {V}/comb*",
        "ls -d {V}/*/*",
        "ls -d {V}/**",
        "ls -dR {V}/comb*",
        "grep -rn combine {V}",
        "rg combine {V}",
        "find {V} -name x",
        "tree {V}",
        "fd x {V}",
        "du {V}",
    )

    def _fills(self, tmp_path: Path, command: str) -> str:
        site = _dependency_tree(tmp_path)
        return command.replace("{V}", str(site)).replace("{R}", str(tmp_path))

    @pytest.mark.parametrize("command", allowance)
    def test_allowed_case_is_not_rejected(self, tmp_path: Path, command: str) -> None:
        (tmp_path / ".venv").mkdir()
        filled = self._fills(tmp_path, command)
        data = {"tool_name": "Bash", "tool_input": {"command": filled}, "cwd": str(tmp_path)}
        assert bash_hit(filled, str(tmp_path)) is None
        assert deny_reason(data) is None or rewrite_for(data) is not None

    @pytest.mark.parametrize("command", rejection)
    def test_scanning_case_stays_rejected(self, tmp_path: Path, command: str) -> None:
        filled = self._fills(tmp_path, command)
        data = {"tool_name": "Bash", "tool_input": {"command": filled}, "cwd": str(tmp_path)}
        assert deny_reason(data) is not None

    def test_recursive_grep_with_dependency_name_in_pipe_filter_passes_with_exclusion_argument(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".venv").mkdir()
        command = f'cd {tmp_path} && grep -rn "x" --include=* . | grep -v ".venv/" | head'
        data = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path)}
        fixed = rewrite_for(data)
        assert fixed is not None and "--exclude-dir=.venv" in fixed["command"]

    def test_read_allowed_and_grep_glob_rejected(self) -> None:
        assert tool_hit("Read", {"file_path": "/p/.venv/lib/x.py"}) is None
        assert tool_hit("Grep", {"pattern": "x", "path": "/p/.venv/lib"}) == ".venv"
        assert tool_hit("Glob", {"pattern": "**/*.py", "path": "/p/venv"}) == "venv"


class TestWrappingForms:
    """The surrounding shell syntax does not change the decision, e.g. a loop header must not be treated as a lookup."""

    inner_allow = (
        "ls {V}",
        "cat {V}/x.py",
        "du -sh {V}",
        "readlink {E}",
        "test -d {E}",
    )
    inner_deny = (
        "grep -rn combine {V}",
        "find {V} -name x",
        "ls -R {V}",
        "rg combine {V}",
    )
    appearance = (
        "{cmd}",
        "for v in a; do {cmd}; done",
        "while true; do {cmd}; done",
        "if true; then {cmd}; fi",
        "if false; then :; else {cmd}; fi",
        "case a in a) {cmd};; esac",
        "{{ {cmd}; }}",
        "( {cmd} )",
        "X=$({cmd})",
        "FOO=1 {cmd}",
        "env FOO=1 {cmd}",
        "command {cmd}",
        "time {cmd}",
        "! {cmd}",
        "true && {cmd}",
        "{cmd} 2>/dev/null | head",
    )

    def _fills(self, tmp_path: Path, command: str) -> str:
        site = _dependency_tree(tmp_path)
        return command.replace("{V}", str(site)).replace("{E}", str(tmp_path / "venv"))

    @pytest.mark.parametrize("appearance", appearance)
    @pytest.mark.parametrize("inner", inner_allow)
    def test_allowance_is_allowance_even_when_wrapped(self, tmp_path: Path, inner: str, appearance: str) -> None:
        command = self._fills(tmp_path, appearance.format(cmd=inner))
        data = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path)}
        assert bash_hit(command, str(tmp_path)) is None, command
        assert deny_reason(data, env={}) is None, command

    @pytest.mark.parametrize("appearance", appearance)
    @pytest.mark.parametrize("inner", inner_deny)
    def test_rejection_is_rejection_even_when_wrapped(self, tmp_path: Path, inner: str, appearance: str) -> None:
        command = self._fills(tmp_path, appearance.format(cmd=inner))
        data = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path)}
        assert deny_reason(data, env={}) is not None, command


class TestPreviouslyDeniedCalls:

    def test_incident_command_original_text_passes(self, tmp_path: Path) -> None:
        _dependency_tree(tmp_path)
        venv = tmp_path / "venv"
        command = (
            f'for v in {venv} /tmp/none/.venv-cad; do echo "== $v"; readlink "$v"; ls "$v"; '
            f'cat "$v/pyvenv.cfg"; du -sh "$v"; done'
        )
        data = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path)}
        assert bash_hit(command, str(tmp_path)) is None
        assert deny_reason(data, env={}) is None

    @pytest.mark.parametrize(
        "command",
        [
            "if test -d {E}; then echo ok; fi",
            "if [ -d {E} ]; then ls {E}; fi",
            "{{ ls {E}; }}",
            "FOO=1 ls {E}",
            "env FOO=1 ls {E}",
            "command ls {E}",
            "time ls {E}",
            "cd {E} && ls",
            "uv venv {E}",
            "python3 -m venv {E}",
            "rm -rf {E}",
            "ls {E} {E}/lib",
            "while read p; do :; done < {E}/pyvenv.cfg",
            "case {E} in *) ls -d {E};; esac",
        ],
    )
    def test_calls_that_do_not_scan_the_folder_pass_through(self, tmp_path: Path, command: str) -> None:
        _dependency_tree(tmp_path)
        filled = command.replace("{E}", str(tmp_path / "venv"))
        data = {"tool_name": "Bash", "tool_input": {"command": filled}, "cwd": str(tmp_path)}
        assert bash_hit(filled, str(tmp_path)) is None, filled
        assert deny_reason(data, env={}) is None, filled


class TestCallsScannedEvenWhenWrapped:
    def test_header_glob_is_caught(self, tmp_path: Path) -> None:
        site = _dependency_tree(tmp_path)
        command = f'for d in {site}/*; do grep -rn x "$d"; done'
        assert bash_hit(command, str(tmp_path)) == "venv"

    def test_multi_item_glob_viewing_is_caught(self, tmp_path: Path) -> None:
        site = _dependency_tree(tmp_path)
        assert bash_hit(f"cat {site}/*.py", str(tmp_path)) == "venv"

    @pytest.mark.parametrize("command", ["grep -rn x .", "rg x .", "find . -name '*.py'", "rg x"])
    def test_recursive_search_inside_dependency_folder_is_caught(self, tmp_path: Path, command: str) -> None:
        site = _dependency_tree(tmp_path)
        filled = f"cd {site} && {command}"
        data = {"tool_name": "Bash", "tool_input": {"command": filled}, "cwd": str(tmp_path)}
        assert bash_hit(filled, str(tmp_path)) == "venv", filled
        assert rewrite_for(data, env={}) is None, filled
        assert deny_reason(data, env={}) is not None, filled

    @pytest.mark.parametrize(
        "command",
        [
            "sed -n 1,5p x.py | grep -E x; grep -n x -r {P}/src | head",
            "grep -rn -i x {P}/src --include=* -I --exclude-dir=.git 2>/dev/null",
            "grep -rn -e x {P}/src {P}/README.md",
            "find {P}/src -name '*.py'",
            "rg x {P}/src",
            "ls -R {P}/src",
            "P={P}/src; grep -rn x $P",
        ],
    )
    def test_walk_of_other_roots_from_dependency_folder_passes(self, tmp_path: Path, command: str) -> None:
        site = _dependency_tree(tmp_path / "bot")
        project = tmp_path / "project"
        (project / "src").mkdir(parents=True)
        filled = f"cd {site} && " + command.replace("{P}", str(project))
        data = {"tool_name": "Bash", "tool_input": {"command": filled}, "cwd": str(tmp_path)}
        assert bash_hit(filled, str(tmp_path)) is None, filled
        assert deny_reason(data, env={}) is None, filled

    @pytest.mark.parametrize(("command", "hit"), [
        ("grep -rn combine {S}/x.py", None),
        ("grep -n combine -r {T}/venv/lib/python*/site-packages/x.py", None),
        ("cd {S} && grep -rn combine x.py", None),
        ("grep -rn combine {S}/x.py {S}", "venv"),
        ("grep -rn combine {T}/venv/lib/*", "venv"),
        ("grep -rn combine {S}/missing.py", "venv"),
        ("cp -r {S}/x.py {S} /tmp/copy", "venv"),
    ])
    def test_recursive_grep_naming_only_files_passes(self, tmp_path: Path, command: str, hit: str | None) -> None:
        site = _dependency_tree(tmp_path)
        filled = command.replace("{S}", str(site)).replace("{T}", str(tmp_path))
        assert bash_hit(filled, str(tmp_path)) == hit, filled

    def test_glob_in_cd_argument_opens_nothing(self, tmp_path: Path) -> None:
        _dependency_tree(tmp_path)
        entered = f"cd {tmp_path}/venv/lib/python3.*/site-packages"
        assert bash_hit(f"{entered} && sed -n 1,5p x.py", str(tmp_path)) is None
        assert bash_hit(f"{entered} && grep -rn x .", str(tmp_path)) == "venv"
        assert bash_hit(f"{entered} && cat *.py; cat {tmp_path}/venv/lib/*", str(tmp_path)) == "venv"

    @pytest.mark.parametrize(
        "command",
        [
            "grep -rn x",
            "grep -rn x {P}/src .",
            "grep -rn x pip {P}/src",
            "grep -rn x $UNKNOWN",
            "grep -rn /x/y",
            "grep -rn x --exclude-from {P}/skip.txt",
            "find -name '*.py' -newer {P}/src",
            "find {P}/src . -name '*.py'",
            "rg x {P}/../bot/venv/lib",
            "ls -R",
            "ls -R > {P}/list.txt",
            "grep -rn x 2>/dev/null",
            "grep -rn x > {P}/hits.txt",
        ],
    )
    def test_walk_that_still_reaches_dependency_folder_is_caught(self, tmp_path: Path, command: str) -> None:
        site = _dependency_tree(tmp_path / "bot")
        (tmp_path / "project" / "src").mkdir(parents=True)
        filled = f"cd {site} && " + command.replace("{P}", str(tmp_path / "project"))
        assert bash_hit(filled, str(tmp_path)) == "venv", filled

    def test_blocked_when_session_is_inside_dependency_folder(self, tmp_path: Path) -> None:
        site = _dependency_tree(tmp_path)
        assert bash_hit("grep -rn x .", str(site)) == "venv"

    @pytest.mark.parametrize(
        "command",
        [
            "echo {S} | xargs grep -rn x",
            "printf '%s\\n' {S} | xargs -n1 grep -rn x",
            "echo {S} | xargs -I{} grep -rn x {}",
            "echo {S} | xargs ls -R",
            'V={S}; grep -rn x "$V"',
            "V={S} && grep -rn x $V",
            'export V={S}; grep -rn x "${V}"',
            'V={S}; echo $V | xargs grep -rn x',
        ],
    )
    def test_path_carried_between_segments_is_caught(self, tmp_path: Path, command: str) -> None:
        site = _dependency_tree(tmp_path)
        filled = command.replace("{S}", str(site))
        assert bash_hit(filled, str(tmp_path)) == "venv", filled

    @pytest.mark.parametrize(
        "command",
        [
            "echo {P} | xargs grep -rn x",
            "echo hello | xargs grep -rn x",
            "echo {S} | xargs cat",
            "echo {S} | xargs grep x",
            "find . -name '*.py' | xargs grep -rn x",
            'V={P}; grep -rn x "$V"',
            'V=$(pwd); grep -rn x "$V"',
            'V={S}; V=$(pwd); grep -rn x "$V"',
            'V={S}; grep -rn x "$W"',
            'V={S}; grep -rn "$V" {P}',
            'V={S} grep -rn x "$V"',
            "echo {S}; xargs grep -rn x",
        ],
    )
    def test_carried_value_that_is_not_a_vendored_walk_passes(self, tmp_path: Path, command: str) -> None:
        site = _dependency_tree(tmp_path)
        project = tmp_path / "project"
        project.mkdir()
        filled = command.replace("{S}", str(site)).replace("{P}", str(project))
        assert bash_hit(filled, str(tmp_path)) is None, filled


class TestNamedPackage:
    """A walk of one small package the command names is a lookup, not a scan of every installed package."""

    def _modules(self, root: Path) -> Path:
        modules = root / "app" / "node_modules"
        for package in ("expo-dev-menu", "expo-dev-menu-interface", "@scope/kit"):
            (modules / package / "ios").mkdir(parents=True)
            (modules / package / "ios" / "x.swift").write_text("combine\n")
        return modules

    def _verdict(self, command: str, modules: Path) -> str | None:
        filled = command.replace("{N}", str(modules))
        data = {"tool_name": "Bash", "tool_input": {"command": filled}, "cwd": str(modules.parent)}
        assert (deny_reason(data, env={}) is None) == (bash_hit(filled, str(modules.parent)) is None), filled
        return bash_hit(filled, str(modules.parent))

    @pytest.mark.parametrize(
        "command",
        [
            "grep -rlE 'a|b' {N}/expo-dev-menu* {N}/expo-dev-menu/ios 2>/dev/null | head",
            "grep -rn -B3 combine node_modules/expo-dev-menu/ios/ node_modules/@scope/kit | head",
            "J={N}/expo-dev-menu; F=$(find $J/ios -name x.swift | head -1)",
            "cd {N}/expo-dev-menu && grep -rn combine .",
            "cd {N}/expo-dev-menu && find . -name '*.swift'",
            "ls -R {N}/expo-dev-menu",
            "rg --no-config combine {N}/expo-dev-menu",
            "grep -rn combine {N}/expo-dev-menu/gone {N}/expo-dev-menu/ios",
            'for f in {N}/expo-dev-menu/ios/*.swift; do cat "$f"; done',
        ],
    )
    def test_walk_of_a_small_named_package_passes(self, tmp_path: Path, command: str) -> None:
        assert self._verdict(command, self._modules(tmp_path)) is None

    @pytest.mark.parametrize(
        "command",
        [
            "grep -rn combine {N}",
            "grep -rn combine {N}/*",
            "grep -rn combine {N}/@scope",
            "grep -rn combine {N}/expo-dev-menu {N}",
            "grep -rn combine {N}/expo-dev-menu/../",
            "grep -rn combine {N}/missing",
            "cd {N} && grep -rn combine .",
            "cp -r {N}/expo-dev-menu /tmp/copy",
            "grep -rn combine {N}/expo-dev-menu {N}/*",
            "cat {N}/*/ios/x.swift",
            "cat {N}/expo-dev-menu/**",
        ],
    )
    def test_walk_that_is_not_one_named_package_is_caught(self, tmp_path: Path, command: str) -> None:
        assert self._verdict(command, self._modules(tmp_path)) == "node_modules"

    def test_large_package_is_caught(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        modules = self._modules(tmp_path)
        command = "grep -rn combine {N}/expo-dev-menu {N}/expo-dev-menu-interface"
        monkeypatch.setattr("slack_cli_agent.guard.pretool.vendor_path_guard.MAX_PACKAGE_ENTRIES", 4)
        assert self._verdict(command, modules) is None
        monkeypatch.setattr("slack_cli_agent.guard.pretool.vendor_path_guard.MAX_PACKAGE_ENTRIES", 3)
        assert self._verdict(command, modules) == "node_modules"

    def test_search_that_ripgreprc_empties_is_caught(self, tmp_path: Path) -> None:
        """guard/ripgreprc drops every vendored path, so these would report no match for text that is there."""
        package = self._modules(tmp_path) / "expo-dev-menu"
        assert bash_hit(f"rg combine {package}", str(tmp_path)) == "node_modules"
        assert tool_hit("Grep", {"pattern": "combine", "path": str(package)}) == "node_modules"
        assert "grep -rn" in REASON.format(where="node_modules")

    def test_ls_through_a_version_glob_passes_when_it_names_one_directory(self, tmp_path: Path) -> None:
        _dependency_tree(tmp_path)
        command = "ls venv/lib/*/site-packages | grep -i x"
        assert bash_hit(command, str(tmp_path)) is None
        (tmp_path / "venv" / "lib" / "python3.13" / "site-packages").mkdir(parents=True)
        assert bash_hit(command, str(tmp_path)) == "venv"


class TestShellInsideQuotes:
    def test_sh_c_body_is_inspected_by_the_same_baseline(self, tmp_path: Path) -> None:
        site = _dependency_tree(tmp_path)
        assert bash_hit(f'bash -c "grep -rn x {site}"', str(tmp_path)) == "venv"
        assert bash_hit(f'sh -c "ls {site}"', str(tmp_path)) is None


class TestReasonTextComparison:
    def test_a_command_marked_as_not_blocking_actually_passes(self, tmp_path: Path) -> None:
        site = _dependency_tree(tmp_path)
        venv = tmp_path / "venv"
        for command in (
            f"ln -s {venv} /tmp/none-link",
            f"readlink {venv}",
            f"stat {venv}",
            f"test -d {venv}",
            f"ls {venv}",
            f"cat {venv}/pyvenv.cfg",
            f"du -sh {venv}",
            f"wc -l {site}/x.py",
            f"file {site}/x.py",
            f"{venv}/bin/python -m pytest -q",
            f"rm -rf {venv}",
            f"uv venv {venv}",
        ):
            data = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path)}
            assert bash_hit(command, str(tmp_path)) is None, command
            assert deny_reason(data, env={}) is None, command
