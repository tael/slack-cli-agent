"""PostToolUse parallel_nudge: a run of single lookups gets a reminder."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hook_support import assistant_row, human_row, run_hook, tool_result_row

from slack_cli_agent.guard.posttool import parallel_nudge


class TestParallelNudge:
    def _payload(self, tmp_path: Path, records: list[dict[str, Any]]) -> dict[str, Any]:
        path = tmp_path / "transcript.jsonl"
        path.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8",
        )
        return {"hook_event_name": "PostToolUse", "transcript_path": str(path)}

    def _single_reads(self, n: int) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = [human_row()]
        for i in range(n):
            records += [assistant_row(f"m{i}", ("Read", {"file_path": f"/f{i}"})), tool_result_row()]
        return records

    def test_단일_조회가_세번_이어지면_알린다(self, tmp_path: Path) -> None:
        result, proc = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, self._single_reads(3)))
        assert proc.returncode == 0
        assert result is not None
        out = result["hookSpecificOutput"]
        assert out["hookEventName"] == "PostToolUse"
        assert "3번" in out["additionalContext"]
        assert "permissionDecision" not in out

    def test_두번이면_조용하다(self, tmp_path: Path) -> None:
        result, proc = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, self._single_reads(2)))
        assert proc.returncode == 0
        assert result is None

    def test_묶어_부른_응답이_끼면_다시_센다(self, tmp_path: Path) -> None:
        records = [
            *self._single_reads(2),
            assistant_row("mb", ("Read", {"file_path": "/a"}), ("Grep", {"pattern": "x"})), tool_result_row(),
            assistant_row("mc", ("Glob", {"pattern": "*"})), tool_result_row(),
        ]
        result, _ = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, records))
        assert result is None

    def test_새_요청이_오면_센_것을_버린다(self, tmp_path: Path) -> None:
        records = [
            *self._single_reads(2), human_row("다음 일"),
            assistant_row("n1", ("Read", {"file_path": "/x"})), tool_result_row(),
        ]
        result, _ = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, records))
        assert result is None

    def test_Bash_한_줄에_묶은_조회를_센다(self) -> None:
        count = parallel_nudge.bash_lookups
        assert count("cd /r; ls src; grep -n x a.py") == 2
        assert count("grep -rn x . 2>&1 | head -20") == 1
        assert count("echo ---; cat a && cat b || true") == 2
        assert count("rg 'a;b' src") == 1
        assert count("python3 - <<'EOF'\nimport os\nprint(1)\nprint(2)\nEOF") == 1
        assert count("X=1 cat a\nwc -l b") == 2
        assert parallel_nudge.is_bundled("Bash", {"command": "cat a; cat b"}) is True
        assert parallel_nudge.is_bundled("Read", {"file_path": "/a"}) is False

    def test_준비_검사_예약어_주석_중복은_조회로_세지_않는다(self) -> None:
        count = parallel_nudge.bash_lookups
        assert count("cat f; pwd") == 1
        assert count("cat f; date") == 1
        assert count("cat f; cat f") == 1
        assert count("[ -f x ] && cat x") == 1
        assert count("test -d d && ls d") == 1
        assert count("if [ -f x ]; then cat x; fi") == 1
        assert count("{ cat f; }") == 1
        assert count("for f in a; do cat $f; done") == 1
        assert count("cat f # a; b") == 1
        assert count("# don't\ncat a\ncat b") == 2
        assert count("make 2>&1 |& grep x") == 1
        assert count("echo `ls; pwd`; cat a") == 1

    def test_묶은_Bash_가_끼면_알리지_않는다(self, tmp_path: Path) -> None:
        records = [
            *self._single_reads(2),
            assistant_row("mb", ("Bash", {"command": "cat a; grep x b"})), tool_result_row(),
        ]
        result, _ = run_hook(parallel_nudge.HOOK_SCRIPT, self._payload(tmp_path, records))
        assert result is None

    def test_쓰기_명령은_조회로_세지_않는다(self) -> None:
        assert parallel_nudge.is_read("Bash", {"command": "git push origin main"}) is False
        assert parallel_nudge.is_read("Bash", {"command": "rg foo src"}) is True
        assert parallel_nudge.is_read("mcp__slack__slack_search", {}) is True
        assert parallel_nudge.is_read("mcp__slack__slack_post_message", {}) is False
        assert parallel_nudge.is_read("Edit", {}) is False
        # serial_read_guard rejects on this judgment, so signals, copies, in-place edits and script writes must not
        # count as lookups.
        for command in (
            "kill -TERM 123", "cp a b", "sed -i '' s/a/b/ f", "echo x | tee out",
            "python3 - <<'EOF'\nopen(p, 'w').write(s)\nEOF",
        ):
            assert parallel_nudge.is_read("Bash", {"command": command}) is False, command
        assert parallel_nudge.is_read("Bash", {"command": "grep -n x f.py | head; git log -3"}) is True

    def test_설치와_시험_실행은_조회로_세지_않는다(self) -> None:
        # A virtualenv pip install was counted as consecutive single lookups and rejected.
        for command in (
            "cd /w; .venv-cad/bin/python -m pip install -q matplotlib 2>&1 | tail -3",
            "pip install foo", "pip3 install foo", "uv pip install --python .venv/bin/python x",
            "uv sync", "python3 -m venv env", "npm ci", "brew install jq",
            ".venv/bin/python -m pytest -q tests/unit", "pytest -x",
            "git worktree add -b b /tmp/w HEAD",
        ):
            assert parallel_nudge.is_read("Bash", {"command": command}) is False, command
        for command in ("pip show foo", "pip list | head", "uv pip list", "rg pytest src"):
            assert parallel_nudge.is_read("Bash", {"command": command}) is True, command

    def test_대화록이_없어도_실패하지_않는다(self, tmp_path: Path) -> None:
        result, proc = run_hook(
            parallel_nudge.HOOK_SCRIPT, {"transcript_path": str(tmp_path / "없음.jsonl")},
        )
        assert proc.returncode == 0
        assert result is None
