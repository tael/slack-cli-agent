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
    MARKER,
    REASON,
    VENDOR_SEGMENTS,
    bash_hit,
    decide,
    deny_reason,
    recursive_hit,
    tool_hit,
    vendored,
)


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
        """가상환경을 쓰는 것과 그 안을 읽는 것은 다르다."""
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
        assert bash_hit(f"cat {site}/x.py") == "venv"
        assert bash_hit(f"grep -rn combine {tmp_path}/venv/lib") == "venv"
        assert bash_hit(f"ls -la {tmp_path}/node_modules") == "node_modules"

    def test_실존하지_않는_경로_리터럴은_통과한다(self, tmp_path: Path) -> None:
        assert bash_hit("python scan.py --pattern '/venv/'") is None
        assert bash_hit("python scan.py /venv/lib/x.py") is None
        assert bash_hit(f"cat {tmp_path}/nothing/venv/lib/x.py") is None

    def test_실존하지_않는_상대_경로는_통과한다(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        assert bash_hit("cat venv/lib/x.py") is None
        (tmp_path / "venv").mkdir()
        assert bash_hit("cat venv/lib/x.py") == "venv"

    def test_가상환경_실행은_통과한다(self) -> None:
        assert bash_hit(".venv/bin/python -m pytest tests/unit -q") is None
        assert bash_hit("source /p/venv/bin/activate && python x.py") is None

    def test_제외_인자는_통과한다(self) -> None:
        """탐색을 좁히는 인자가 막히면 규칙이 거꾸로 선다."""
        assert bash_hit("grep -rn x . --exclude-dir=node_modules") is None
        assert bash_hit("rg x --glob '!**/.venv/**' src") is None

    def test_의존성_이름만_든_명령은_통과한다(self) -> None:
        assert bash_hit("python -m pip show pygments") is None
        assert bash_hit("echo venv") is None


class Test도구호출:
    def test_읽기와_검색_도구도_같은_기준이다(self) -> None:
        assert tool_hit("Read", {"file_path": "/p/venv/lib/python3.14/site-packages/x.py"}) == "venv"
        assert tool_hit("Grep", {"pattern": "combine", "path": "/p/.venv/lib"}) == ".venv"
        assert tool_hit("Glob", {"pattern": "**/*.py", "path": "/p/node_modules"}) == "node_modules"
        assert tool_hit("NotebookEdit", {"notebook_path": "/p/venv/share/x.ipynb"}) == "venv"

    def test_저장소_파일_호출은_통과한다(self) -> None:
        assert tool_hit("Read", {"file_path": "/p/src/x.py"}) is None
        assert tool_hit("Grep", {"pattern": "venv", "path": "/p/src"}) is None


class Test판정과문구:
    def test_끈_턴에서는_판정하지_않는다(self) -> None:
        데이터 = {"tool_name": "Read", "tool_input": {"file_path": "/p/venv/lib/x.py"}}
        assert decide(데이터, env={}) == "venv"
        assert decide(데이터, env={"VENDOR_PATH_GUARD": "0"}) is None
        assert decide(데이터, env={"VENDOR_PATH_GUARD": "off"}) is None

    def test_입력이_없으면_통과한다(self) -> None:
        assert decide({"tool_name": "Read"}, env={}) is None
        assert decide({"tool_name": "Bash", "tool_input": {}}, env={}) is None

    def test_거부_문구가_표식으로_시작한다(self) -> None:
        assert REASON.format(where="venv").startswith(MARKER)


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
