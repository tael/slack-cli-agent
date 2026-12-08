from __future__ import annotations

from pathlib import Path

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
def _리그렙_설정_없음(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run inside a bot turn, RIPGREP_CONFIG_PATH would be set and change the rg decision. Tests assume no config."""
    monkeypatch.delenv("RIPGREP_CONFIG_PATH", raising=False)


def _의존성_트리(root: Path) -> Path:
    site = root / "venv" / "lib" / "python3.14" / "site-packages"
    site.mkdir(parents=True)
    (site / "x.py").write_text("combine\n")
    return site


class Test경로판정:
    def test_가상환경_안의_패키지_소스는_걸린다(self) -> None:
        경로 = "/Users/t/.rei/venv/lib/python3.14/site-packages/pip/_vendor/pygments/unistring.py"
        assert vendored(경로) == "venv"

    def test_의존성_디렉터리_이름들을_본다(self) -> None:
        assert vendored("/p/.venv/lib/x.py") == ".venv"
        assert vendored("/p/node_modules/react/index.js") == "node_modules"
        assert vendored("/p/.tox/py314/log.txt") == ".tox"
        assert vendored("/usr/lib/python3/dist-packages/x.py") == "dist-packages"
        assert vendored("~/x/site-packages/y.py") == "site-packages"

    def test_실행_파일은_통과한다(self) -> None:
        """Using the virtual environment is different from reading inside it."""
        assert vendored("/p/.venv/bin/python") is None
        assert vendored("/p/venv/bin/activate") is None
        assert vendored("/p/venv/Scripts/python.exe") is None

    def test_저장소_경로는_통과한다(self) -> None:
        assert vendored("src/slack_cli_agent/engine/claude.py") is None
        assert vendored("/p/venv-tools/run.py") is None
        assert vendored("/p/environments/venvless.py") is None


class TestBash명령:
    def test_의존성_사본을_여는_명령은_걸린다(self, tmp_path: Path) -> None:
        site = _의존성_트리(tmp_path)
        (tmp_path / "node_modules").mkdir()
        assert bash_hit(f"cp {site}/x.py /tmp/x") == "venv"
        assert bash_hit(f"grep -rn combine {tmp_path}/venv/lib") == "venv"
        assert bash_hit(f"ls -R {tmp_path}/node_modules") == "node_modules"

    def test_환경변수로_가상환경_폴더를_가리키기만_하면_통과한다(self, tmp_path: Path) -> None:
        _의존성_트리(tmp_path)
        env_dir = f"{tmp_path}/venv"
        assert bash_hit(f"UV_PROJECT_ENVIRONMENT={env_dir} uv run --no-sync mypy src") is None
        assert bash_hit(f"export VIRTUAL_ENV={env_dir}/; uv run pytest") is None
        # # Still blocked when the value is a file in a folder or a command argument scans the folder
        assert bash_hit(f"X={env_dir}/lib ls -R {env_dir}/lib") == "venv"
        assert bash_hit(f"UV_PROJECT_ENVIRONMENT={env_dir} grep -rn x {env_dir}") == "venv"

    def test_다른_파일에_가상환경_경로_문자열을_쓰기만_하면_통과한다(self, tmp_path: Path) -> None:
        """A command that uses sed to put an environment variable line into another script file is not a read."""
        _의존성_트리(tmp_path)
        env_dir = f"{tmp_path}/venv"
        line = f"export UV_PROJECT_ENVIRONMENT={env_dir}"
        assert bash_hit(f"sed -i '' '1a\\\n{line}\n' /tmp/job.sh") is None
        assert bash_hit(f"sed -i -e 's|X|{env_dir}|' /tmp/job.sh") is None
        assert bash_hit(f"echo '{line}' >> /tmp/job.sh") is None
        assert bash_hit(f"printf '%s\\n' '{line}' | tee -a /tmp/job.sh") is None
        # # Still blocked when echo lists via a glob
        assert bash_hit(f"echo {env_dir}/lib/*") == "venv"

    def test_실존하지_않는_경로_리터럴은_통과한다(self, tmp_path: Path) -> None:
        assert bash_hit("python scan.py --pattern '/venv/'") is None
        assert bash_hit("python scan.py /venv/lib/x.py") is None
        assert bash_hit(f"cat {tmp_path}/nothing/venv/lib/x.py") is None

    def test_실존하지_않는_상대_경로는_통과한다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        assert bash_hit("cp venv/lib/x.py /tmp/x") is None
        (tmp_path / "venv").mkdir()
        assert bash_hit("cp venv/lib/x.py /tmp/x") == "venv"

    def test_가상환경_실행은_통과한다(self) -> None:
        assert bash_hit(".venv/bin/python -m pytest tests/unit -q") is None
        assert bash_hit("source /p/venv/bin/activate && python x.py") is None

    def test_제외_인자는_통과한다(self) -> None:
        """If an argument that narrows the search is blocked, the rule works backwards."""
        assert bash_hit("grep -rn x . --exclude-dir=node_modules") is None
        assert bash_hit("rg x --glob '!**/.venv/**' src") is None

    def test_안을_읽지_않는_명령은_통과한다(self, tmp_path: Path) -> None:
        venv = tmp_path / ".venv"
        venv.mkdir()
        assert bash_hit(
            f"cd {tmp_path} && ln -s {venv} .venv-link && "
            "PYTHONPATH=src .venv-link/bin/python -m pytest -q tests/unit; rm .venv-link"
        ) is None
        assert bash_hit(f"readlink {venv}") is None
        assert bash_hit(f"stat {venv}") is None
        assert bash_hit(f"test -d {venv} && echo ok") is None

    def test_링크와_같은_줄의_읽기는_여전히_걸린다(self, tmp_path: Path) -> None:
        site = _의존성_트리(tmp_path)
        assert bash_hit(f"ln -s {tmp_path}/venv v && cp {site}/x.py /tmp/x") == "venv"

    def test_의존성_이름만_든_명령은_통과한다(self) -> None:
        assert bash_hit("python -m pip show pygments") is None
        assert bash_hit("echo venv") is None


class Test도구호출:
    def test_읽기와_검색_도구도_같은_기준이다(self) -> None:
        assert tool_hit("Read", {"file_path": "/p/venv/lib/python3.14/site-packages/x.py"}) is None
        assert tool_hit("Grep", {"pattern": "combine", "path": "/p/.venv/lib"}) == ".venv"
        assert tool_hit("Glob", {"pattern": "**/*.py", "path": "/p/node_modules"}) == "node_modules"
        assert tool_hit("NotebookEdit", {"notebook_path": "/p/venv/share/x.ipynb"}) == "venv"

    def test_저장소_파일_호출은_통과한다(self) -> None:
        assert tool_hit("Read", {"file_path": "/p/src/x.py"}) is None
        assert tool_hit("Grep", {"pattern": "venv", "path": "/p/src"}) is None


class Test판정과문구:
    def test_끈_턴에서는_판정하지_않는다(self) -> None:
        데이터 = {"tool_name": "Grep", "tool_input": {"pattern": "x", "path": "/p/venv/lib"}}
        assert decide(데이터, env={}) == "venv"
        assert decide(데이터, env={"VENDOR_PATH_GUARD": "0"}) is None
        assert decide(데이터, env={"VENDOR_PATH_GUARD": "off"}) is None

    def test_입력이_없으면_통과한다(self) -> None:
        assert decide({"tool_name": "Read"}, env={}) is None
        assert decide({"tool_name": "Bash", "tool_input": {}}, env={}) is None

    def test_거부_문구가_표식으로_시작한다(self) -> None:
        assert REASON.format(where="venv").startswith(MARKER)

    def test_거부_문구가_막지_않는_것을_함께_적는다(self) -> None:
        """A person must be able to tell from the notice alone whether the blocked call was one that is allowed."""
        문구 = REASON.format(where=".venv")
        assert "설치된 라이브러리 폴더" in 문구
        assert "ln -s" in 문구
        assert "pip show" not in 문구


class Test재귀탐색:
    def test_상위_디렉터리_재귀_탐색은_걸린다(self, tmp_path: Path) -> None:
        _의존성_트리(tmp_path)
        for 명령 in (
            f"grep -rn 패턴 {tmp_path}/",
            f"grep -R x {tmp_path}",
            f"grep --recursive x {tmp_path}",
            f"rg x {tmp_path}",
            f"find {tmp_path} -name '*.py'",
            f"ls -lR {tmp_path}",
            f"du -sh {tmp_path}",
            f"tree {tmp_path}",
            f"cd /tmp && ag x {tmp_path}",
        ):
            hit = recursive_hit(명령)
            assert hit is not None, 명령
            assert hit[1] == str(tmp_path / "venv")

    def test_손자_단계의_의존성도_본다(self, tmp_path: Path) -> None:
        (tmp_path / "proj" / ".venv").mkdir(parents=True)
        hit = recursive_hit(f"rg x {tmp_path}")
        assert hit == (str(tmp_path), str(tmp_path / "proj" / ".venv"))

    def test_거부_사유에_위치와_제외_인자_예시가_있다(self, tmp_path: Path) -> None:
        _의존성_트리(tmp_path)
        데이터 = {"tool_name": "Bash", "tool_input": {"command": f"grep -rn x {tmp_path}"}}
        사유 = deny_reason(데이터, env={})
        assert 사유 is not None
        assert 사유.startswith(MARKER)
        assert str(tmp_path / "venv") in 사유
        assert "--exclude-dir=venv" in 사유
        assert "--glob='!**/site-packages/**'" in 사유
        assert 사유 != REASON.format(where="venv")
        assert decide(데이터, env={}) == str(tmp_path / "venv")

    def test_제외_인자가_있으면_통과한다(self, tmp_path: Path) -> None:
        _의존성_트리(tmp_path)
        for 명령 in (
            f"grep -rn x {tmp_path} --exclude-dir=venv",
            f"rg x {tmp_path} --glob='!**/venv/**'",
            f"rg x {tmp_path} -g '!venv'",
            f"find {tmp_path} -name venv -prune -o -name '*.py' -print",
            f"find {tmp_path} -not -path '*/venv/*'",
            f"rg x {tmp_path} --ignore-file ig",
        ):
            assert recursive_hit(명령) is None, 명령

    def test_재귀가_아니거나_의존성이_없으면_통과한다(self, tmp_path: Path) -> None:
        _의존성_트리(tmp_path)
        assert recursive_hit(f"grep -n x {tmp_path}/a.txt") is None
        assert recursive_hit(f"ls {tmp_path}") is None
        assert recursive_hit(f"cat {tmp_path}/a.txt | grep -r x") is None
        (tmp_path / "other").mkdir()
        assert recursive_hit(f"grep -rn x {tmp_path / 'other'}") is None
        assert recursive_hit(f"grep -rn x {tmp_path / 'missing'}") is None

    def test_탐색_상한을_넘는_하위_디렉터리는_훑지_않는다(self, tmp_path: Path) -> None:
        for i in range(40):
            (tmp_path / f"d{i:02d}").mkdir()
        (tmp_path / "d39" / "venv").mkdir()
        assert recursive_hit(f"rg x {tmp_path}") is None
        (tmp_path / "d00" / "venv").mkdir()
        assert recursive_hit(f"rg x {tmp_path}") is not None

    def test_읽기_오류는_통과로_본다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _의존성_트리(tmp_path)

        def 실패(path: object) -> object:
            raise PermissionError("denied")

        monkeypatch.setattr("os.scandir", 실패)
        assert recursive_hit(f"rg x {tmp_path}") is None

    def test_끈_턴에서는_통과한다(self, tmp_path: Path) -> None:
        _의존성_트리(tmp_path)
        데이터 = {"tool_name": "Bash", "tool_input": {"command": f"rg x {tmp_path}"}}
        assert deny_reason(데이터, env={"VENDOR_PATH_GUARD": "0"}) is None


class Test오탐:
    def test_cd_뒤의_점은_cd_한_경로다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Even if the session directory holds a dependency tree, this scans the place moved to with cd."""
        세션 = tmp_path / "session"
        _의존성_트리(세션)
        다른곳 = tmp_path / "other"
        (다른곳 / "src").mkdir(parents=True)
        monkeypatch.chdir(세션)
        명령 = f"cd {다른곳} && grep -rn 패턴 ."
        assert recursive_hit(명령) is None
        데이터 = {"tool_name": "Bash", "cwd": str(세션), "tool_input": {"command": 명령}}
        assert deny_reason(데이터, env={}) is None

    def test_cd_한_곳에_의존성이_있으면_걸린다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        세션 = tmp_path / "session"
        세션.mkdir()
        대상 = tmp_path / "target"
        _의존성_트리(대상)
        monkeypatch.chdir(세션)
        hit = recursive_hit(f"cd {대상} && grep -rn 패턴 .")
        assert hit is not None
        assert hit[1] == str(대상 / "venv")
        hit = recursive_hit("grep -rn 패턴 .", cwd=str(대상))
        assert hit is not None

    def test_cd_뒤의_상대_경로도_cd_한_곳_기준이다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        세션 = tmp_path / "session"
        (세션 / "venv").mkdir(parents=True)
        다른곳 = tmp_path / "other"
        다른곳.mkdir()
        monkeypatch.chdir(세션)
        assert bash_hit("cp venv/lib/x.py /tmp/x") == "venv"
        assert bash_hit(f"cd {다른곳} && cp venv/lib/x.py /tmp/x") is None

    def test_heredoc_본문의_명령은_실행이_아니다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _의존성_트리(tmp_path)
        monkeypatch.chdir(tmp_path)
        for 명령 in (
            f"cat > {tmp_path}/run.sh <<'EOF'\n#!/bin/sh\ngrep -r 패턴 .\nEOF\nchmod +x {tmp_path}/run.sh",
            f"cat > {tmp_path}/run.sh << EOF\ncd /x && grep -rn 패턴 .\nEOF",
            f"cat <<-EOF > {tmp_path}/run.sh\n\tgrep -r 패턴 .\n\tEOF",
            f"python3 - <<'PY'\nprint('grep -r . {tmp_path}/venv/lib/x.py')\nPY",
        ):
            assert recursive_hit(명령) is None, 명령
            assert bash_hit(명령) is None, 명령
            데이터 = {"tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": 명령}}
            assert deny_reason(데이터, env={}) is None, 명령

    def test_heredoc_뒤의_실제_명령은_본다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _의존성_트리(tmp_path)
        monkeypatch.chdir(tmp_path)
        명령 = f"cat > {tmp_path}/run.sh <<'EOF'\necho hi\nEOF\ngrep -rn 패턴 ."
        assert recursive_hit(명령) is not None

    def test_따옴표_안의_명령_글자는_실행이_아니다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _의존성_트리(tmp_path)
        monkeypatch.chdir(tmp_path)
        assert recursive_hit(f"printf '%s\\n' 'grep -r 패턴 .' > {tmp_path}/run.sh") is None
        assert recursive_hit(f"echo \"grep -r 패턴 . | head\" > {tmp_path}/run.sh") is None


class Test넓은_루트는_읽지_않는다:
    @pytest.mark.parametrize("root", ["/", "/Users", "/Volumes", "/net", ACCOUNT_HOME, "/System/Volumes/Data"])
    def test_디스크_최상위와_홈은_목록을_읽지_않는다(self, root: str, monkeypatch: pytest.MonkeyPatch) -> None:
        """/net and /home are automounts so listing them hangs; under home it raises a permission prompt."""
        읽은곳: list[str] = []

        def 기록(path: object) -> object:
            읽은곳.append(str(path))
            raise PermissionError("denied")

        monkeypatch.setattr("os.scandir", 기록)
        assert recursive_hit(f"grep -rn x {root}") is None
        assert recursive_hit("grep -rn x .", cwd=root) is None
        assert root not in 읽은곳

    def test_보호_경로_아래는_읽지_않는다(self, monkeypatch: pytest.MonkeyPatch) -> None:
        읽은곳: list[str] = []

        def 기록(path: object) -> object:
            읽은곳.append(str(path))
            raise PermissionError("denied")

        monkeypatch.setattr("os.scandir", 기록)
        for 경로 in ("Documents/proj", "Library/Application Support", "Desktop"):
            assert recursive_hit(f"rg x '{ACCOUNT_HOME}/{경로}'") is None
        보호 = tuple(f"{ACCOUNT_HOME}/{이름}" for 이름 in ("Library", "Documents", "Desktop"))
        assert not [p for p in 읽은곳 if p.startswith(보호)]

    def test_cd_루트_뒤_점도_읽지_않는다(self, monkeypatch: pytest.MonkeyPatch) -> None:
        읽은곳: list[str] = []
        monkeypatch.setattr("os.scandir", lambda path: 읽은곳.append(str(path)) or iter(()))
        assert recursive_hit("cd / && grep -rn x .") is None
        assert "/" not in 읽은곳


class TestRipgrep설정:
    def test_설정_파일이_모든_의존성_이름을_제외한다(self) -> None:
        줄 = [x for x in RIPGREP_CONFIG_FILE.read_text().splitlines() if x and not x.startswith("#")]
        assert 줄 == [f"--glob=!**/{name}/**" for name in VENDOR_SEGMENTS if name != "site-python"]

    def test_세_엔진_모두_경로를_넣는다(self) -> None:
        for 정책 in (
            ClaudeEnvironmentPolicy(profile_name="봇A"),
            GeminiEnvironmentPolicy(profile_name="봇A"),
            CodexEnvironmentPolicy(profile_name="봇A"),
        ):
            env = 정책.build({"PATH": "/bin"})
            assert env["RIPGREP_CONFIG_PATH"] == str(RIPGREP_CONFIG_FILE)
            assert Path(env["RIPGREP_CONFIG_PATH"]).is_absolute()

    def test_파일이_없으면_넣지_않는다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("slack_cli_agent.engine.environment.RIPGREP_CONFIG_FILE", tmp_path / "none")
        env = ClaudeEnvironmentPolicy(profile_name="봇A").build({"PATH": "/bin"})
        assert "RIPGREP_CONFIG_PATH" not in env


class Test재귀grep자동제외:
    def _트리(self, tmp_path: Path) -> Path:
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "a.py").write_text("combine\n")
        _의존성_트리(tmp_path)
        return tmp_path

    def test_재귀_grep_은_제외_인자를_붙여_통과시킨다(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard import hookkit
        from slack_cli_agent.guard.pretool.vendor_path_guard import GREP_EXCLUDES, check

        root = self._트리(tmp_path)
        명령 = f'cd {root} && grep -rn "combine" --include=*.py . | head -8'
        결과 = check(hookkit.Call({"tool_name": "Bash", "tool_input": {"command": 명령}, "cwd": str(root)}, env={}))
        assert 결과 is not None and not 결과.deny
        assert 결과.updated_input is not None
        새명령 = 결과.updated_input["command"]
        assert f"grep {GREP_EXCLUDES} -rn" in 새명령
        assert 새명령.endswith("| head -8")

    def test_자동_제외한_명령은_사본을_내지_않는다(self, tmp_path: Path) -> None:
        import subprocess

        from slack_cli_agent.guard.pretool.vendor_path_guard import grep_rewrite

        root = self._트리(tmp_path)
        새명령 = grep_rewrite(f"grep -rn combine {root}", str(root), env={})
        assert 새명령 is not None
        out = subprocess.run(새명령, shell=True, capture_output=True, text=True).stdout
        assert "src/a.py" in out
        assert "site-packages" not in out

    def test_의존성_경로를_직접_지목하면_여전히_거부한다(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard import hookkit
        from slack_cli_agent.guard.pretool.vendor_path_guard import check

        root = self._트리(tmp_path)
        명령 = f"grep -rn combine {root}/venv/lib"
        결과 = check(hookkit.Call({"tool_name": "Bash", "tool_input": {"command": 명령}, "cwd": str(root)}, env={}))
        assert 결과 is not None and 결과.deny

    def test_find_는_제외_묶음을_붙여_통과시킨다(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard import hookkit
        from slack_cli_agent.guard.pretool.vendor_path_guard import FIND_PRUNE, check

        root = self._트리(tmp_path)
        입력 = {"tool_name": "Bash", "tool_input": {"command": f"find {root} -name x"}, "cwd": str(root)}
        결과 = check(hookkit.Call(입력, env={}))
        assert 결과 is not None and not 결과.deny
        assert 결과.updated_input == {"command": f"find {root} {FIND_PRUNE} -name x"}

    def test_거부됐던_명령_형태도_통과시킨다(self, tmp_path: Path) -> None:
        """Inside command substitution, two start directories, quoted patterns, redirection."""
        from slack_cli_agent.guard import hookkit
        from slack_cli_agent.guard.pretool.vendor_path_guard import FIND_PRUNE, check

        root = self._트리(tmp_path)
        other = tmp_path / "src"
        명령 = f"T=$(find {root} {other} -name 'a.py' 2>/dev/null | head -1); echo $T"
        결과 = check(hookkit.Call({"tool_name": "Bash", "tool_input": {"command": 명령}, "cwd": str(root)}, env={}))
        assert 결과 is not None and not 결과.deny and 결과.updated_input is not None
        assert f"find {root} {other} {FIND_PRUNE} -name 'a.py' 2>/dev/null |" in 결과.updated_input["command"]

    @pytest.mark.parametrize(
        "식",
        ["", "-name '*.py'", "-type f", "-maxdepth 5 -name '*.py' -o -name '*.txt'", "-name '*.py' -print"],
    )
    def test_다시_쓴_find_는_사본을_내지_않는다(self, tmp_path: Path, 식: str) -> None:
        import subprocess

        from slack_cli_agent.guard.pretool.vendor_path_guard import grep_rewrite

        root = self._트리(tmp_path)
        원래 = f"find {root} {식}".rstrip()
        새명령 = grep_rewrite(원래, str(root), env={})
        assert 새명령 is not None
        run = subprocess.run(새명령, shell=True, capture_output=True, text=True)
        assert run.returncode == 0, run.stderr
        assert "src/a.py" in run.stdout
        assert "site-packages" not in run.stdout
        assert not [line for line in run.stdout.splitlines() if "/venv/" in line]

    @pytest.mark.parametrize("식", ["-name x -delete", "-depth -name x"])
    def test_깊이_우선_find_는_여전히_거부한다(self, tmp_path: Path, 식: str) -> None:
        from slack_cli_agent.guard import hookkit
        from slack_cli_agent.guard.pretool.vendor_path_guard import check

        root = self._트리(tmp_path)
        입력 = {"tool_name": "Bash", "tool_input": {"command": f"find {root} {식}"}, "cwd": str(root)}
        결과 = check(hookkit.Call(입력, env={}))
        assert 결과 is not None and 결과.deny

    def test_find_가_의존성_경로를_직접_지목하면_거부한다(self, tmp_path: Path) -> None:
        from slack_cli_agent.guard import hookkit
        from slack_cli_agent.guard.pretool.vendor_path_guard import check

        root = self._트리(tmp_path)
        입력 = {"tool_name": "Bash", "tool_input": {"command": f"find {root}/venv -name x"}, "cwd": str(root)}
        결과 = check(hookkit.Call(입력, env={}))
        assert 결과 is not None and 결과.deny


class Test리그렙설정:
    def test_설정이_적용된_rg_는_통과한다(self, tmp_path: Path) -> None:
        _의존성_트리(tmp_path)
        env = {"RIPGREP_CONFIG_PATH": str(RIPGREP_CONFIG_FILE)}
        assert recursive_hit(f"rg combine {tmp_path}", env=env) is None

    def test_설정을_끈_rg_는_걸린다(self, tmp_path: Path) -> None:
        _의존성_트리(tmp_path)
        env = {"RIPGREP_CONFIG_PATH": str(RIPGREP_CONFIG_FILE)}
        assert recursive_hit(f"rg --no-config combine {tmp_path}", env=env) is not None

    def test_설정이_없으면_rg_도_걸린다(self, tmp_path: Path) -> None:
        _의존성_트리(tmp_path)
        assert recursive_hit(f"rg combine {tmp_path}", env={}) is not None


class Test완화사례표:
    """(command, whether denied). {V} is the virtual environment's site-packages, {R} the repository holding .venv."""

    허용 = (
        "ls {V}",
        "ls -la {V}",
        "cat {V}/x.py",
        "head -n 5 {V}/x.py",
        "tail {V}/x.py",
        "wc -l {V}/x.py",
        "file {V}/x.py",
        "du -s {V}",
        "ls {V} | grep -i combine",
        "grep combine {V}/x.py",
        "sed -n 1,5p {V}/x.py",
        "awk 'NR==1' {V}/x.py",
        "ls {V} | grep -v .venv/",
        "cd {R} && grep -rn x --include=* . | grep -v .venv/ | head",
        "cd {R} && grep -rn x --include=* . | grep -v node_modules | head",
        "grep -rn x . | grep -v {R}/.venv | head",
    )
    거부 = (
        "ls -R {V}",
        "ls -lR {V}",
        "cat {V}/*.py",
        "grep -rn combine {V}",
        "rg combine {V}",
        "find {V} -name x",
        "tree {V}",
        "fd x {V}",
        "du {V}",
    )

    def _채운다(self, tmp_path: Path, 명령: str) -> str:
        site = _의존성_트리(tmp_path)
        return 명령.replace("{V}", str(site)).replace("{R}", str(tmp_path))

    @pytest.mark.parametrize("명령", 허용)
    def test_허용_사례는_거부하지_않는다(self, tmp_path: Path, 명령: str) -> None:
        (tmp_path / ".venv").mkdir()
        채운 = self._채운다(tmp_path, 명령)
        데이터 = {"tool_name": "Bash", "tool_input": {"command": 채운}, "cwd": str(tmp_path)}
        assert bash_hit(채운, str(tmp_path)) is None
        assert deny_reason(데이터) is None or rewrite_for(데이터) is not None

    @pytest.mark.parametrize("명령", 거부)
    def test_훑는_사례는_계속_거부한다(self, tmp_path: Path, 명령: str) -> None:
        채운 = self._채운다(tmp_path, 명령)
        데이터 = {"tool_name": "Bash", "tool_input": {"command": 채운}, "cwd": str(tmp_path)}
        assert deny_reason(데이터) is not None

    def test_재귀_grep_은_파이프_필터에_의존성_이름이_있어도_제외_인자로_고쳐_통과한다(self, tmp_path: Path) -> None:
        (tmp_path / ".venv").mkdir()
        명령 = f'cd {tmp_path} && grep -rn "x" --include=* . | grep -v ".venv/" | head'
        데이터 = {"tool_name": "Bash", "tool_input": {"command": 명령}, "cwd": str(tmp_path)}
        고침 = rewrite_for(데이터)
        assert 고침 is not None and "--exclude-dir=.venv" in 고침["command"]

    def test_Read_는_허용하고_Grep_Glob_은_거부한다(self) -> None:
        assert tool_hit("Read", {"file_path": "/p/.venv/lib/x.py"}) is None
        assert tool_hit("Grep", {"pattern": "x", "path": "/p/.venv/lib"}) == ".venv"
        assert tool_hit("Glob", {"pattern": "**/*.py", "path": "/p/venv"}) == "venv"


class Test감싸는모양:
    """The surrounding shell syntax does not change the decision, e.g. a loop header must not be treated as a lookup."""

    안쪽_허용 = (
        "ls {V}",
        "cat {V}/x.py",
        "du -sh {V}",
        "readlink {E}",
        "test -d {E}",
    )
    안쪽_거부 = (
        "grep -rn combine {V}",
        "find {V} -name x",
        "ls -R {V}",
        "rg combine {V}",
    )
    모양 = (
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

    def _채운다(self, tmp_path: Path, 명령: str) -> str:
        site = _의존성_트리(tmp_path)
        return 명령.replace("{V}", str(site)).replace("{E}", str(tmp_path / "venv"))

    @pytest.mark.parametrize("모양", 모양)
    @pytest.mark.parametrize("안쪽", 안쪽_허용)
    def test_감싸도_허용은_허용이다(self, tmp_path: Path, 안쪽: str, 모양: str) -> None:
        명령 = self._채운다(tmp_path, 모양.format(cmd=안쪽))
        데이터 = {"tool_name": "Bash", "tool_input": {"command": 명령}, "cwd": str(tmp_path)}
        assert bash_hit(명령, str(tmp_path)) is None, 명령
        assert deny_reason(데이터, env={}) is None, 명령

    @pytest.mark.parametrize("모양", 모양)
    @pytest.mark.parametrize("안쪽", 안쪽_거부)
    def test_감싸도_거부는_거부다(self, tmp_path: Path, 안쪽: str, 모양: str) -> None:
        명령 = self._채운다(tmp_path, 모양.format(cmd=안쪽))
        데이터 = {"tool_name": "Bash", "tool_input": {"command": 명령}, "cwd": str(tmp_path)}
        assert deny_reason(데이터, env={}) is not None, 명령


class Test거부됐던_호출:

    def test_사고_명령_원문이_통과한다(self, tmp_path: Path) -> None:
        _의존성_트리(tmp_path)
        venv = tmp_path / "venv"
        명령 = (
            f'for v in {venv} /tmp/none/.venv-cad; do echo "== $v"; readlink "$v"; ls "$v"; '
            f'cat "$v/pyvenv.cfg"; du -sh "$v"; done'
        )
        데이터 = {"tool_name": "Bash", "tool_input": {"command": 명령}, "cwd": str(tmp_path)}
        assert bash_hit(명령, str(tmp_path)) is None
        assert deny_reason(데이터, env={}) is None

    @pytest.mark.parametrize(
        "명령",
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
    def test_폴더를_훑지_않는_호출은_통과한다(self, tmp_path: Path, 명령: str) -> None:
        _의존성_트리(tmp_path)
        채운 = 명령.replace("{E}", str(tmp_path / "venv"))
        데이터 = {"tool_name": "Bash", "tool_input": {"command": 채운}, "cwd": str(tmp_path)}
        assert bash_hit(채운, str(tmp_path)) is None, 채운
        assert deny_reason(데이터, env={}) is None, 채운


class Test감싸도_훑는_호출:
    def test_헤더의_glob_은_걸린다(self, tmp_path: Path) -> None:
        site = _의존성_트리(tmp_path)
        명령 = f'for d in {site}/*; do grep -rn x "$d"; done'
        assert bash_hit(명령, str(tmp_path)) == "venv"

    def test_여러건_glob_열람은_걸린다(self, tmp_path: Path) -> None:
        site = _의존성_트리(tmp_path)
        assert bash_hit(f"cat {site}/*.py", str(tmp_path)) == "venv"

    @pytest.mark.parametrize("명령", ["grep -rn x .", "rg x .", "find . -name '*.py'", "rg x"])
    def test_의존성_폴더_안에서_돈_재귀_탐색은_걸린다(self, tmp_path: Path, 명령: str) -> None:
        site = _의존성_트리(tmp_path)
        채운 = f"cd {site} && {명령}"
        데이터 = {"tool_name": "Bash", "tool_input": {"command": 채운}, "cwd": str(tmp_path)}
        assert bash_hit(채운, str(tmp_path)) == "venv", 채운
        assert rewrite_for(데이터, env={}) is None, 채운
        assert deny_reason(데이터, env={}) is not None, 채운

    def test_세션이_의존성_폴더_안이면_걸린다(self, tmp_path: Path) -> None:
        site = _의존성_트리(tmp_path)
        assert bash_hit("grep -rn x .", str(site)) == "venv"

    @pytest.mark.parametrize(
        "명령",
        ["echo {S} | xargs grep -rn x", 'V={S}; grep -rn x "$V"'],
    )
    @pytest.mark.xfail(strict=True, reason="알려진 미탐. 우회 경로를 기록만 해 둔다")
    def test_우회_경로는_아직_못_잡는다(self, tmp_path: Path, 명령: str) -> None:
        site = _의존성_트리(tmp_path)
        채운 = 명령.replace("{S}", str(site))
        assert bash_hit(채운, str(tmp_path)) is not None


class Test따옴표안의_셸:
    def test_sh_c_본문도_같은_기준으로_본다(self, tmp_path: Path) -> None:
        site = _의존성_트리(tmp_path)
        assert bash_hit(f'bash -c "grep -rn x {site}"', str(tmp_path)) == "venv"
        assert bash_hit(f'sh -c "ls {site}"', str(tmp_path)) is None


class Test사유문대조:
    def test_막지_않는다고_적은_명령은_실제로_통과한다(self, tmp_path: Path) -> None:
        site = _의존성_트리(tmp_path)
        venv = tmp_path / "venv"
        for 명령 in (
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
            데이터 = {"tool_name": "Bash", "tool_input": {"command": 명령}, "cwd": str(tmp_path)}
            assert bash_hit(명령, str(tmp_path)) is None, 명령
            assert deny_reason(데이터, env={}) is None, 명령
