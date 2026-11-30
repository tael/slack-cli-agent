from __future__ import annotations

from slack_cli_agent.guard.pretool.vendor_path_guard import (
    MARKER,
    REASON,
    bash_hit,
    decide,
    tool_hit,
    vendored,
)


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
    def test_의존성_사본을_여는_명령은_걸린다(self) -> None:
        assert bash_hit("cat /Users/t/.rei/venv/lib/python3.14/site-packages/pip/x.py") == "venv"
        assert bash_hit("grep -rn combine ~/.rei/venv/lib") == "venv"
        assert bash_hit("ls -la /p/node_modules") == "node_modules"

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
