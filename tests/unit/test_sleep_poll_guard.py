"""PreToolUse sleep_poll_guard: an in-turn sleep loop is denied."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hook_support import run_hook

from slack_cli_agent.guard import hookkit
from slack_cli_agent.guard.pretool import sleep_poll_guard


class TestSleepPollGuard:
    @staticmethod
    def _bash(command: str, **extra: Any) -> dict[str, Any]:
        return {"tool_name": "Bash", "session_id": "sp", "tool_input": {"command": command, **extra}}

    WAIT_PY = (
        'timeout 100 python -c "\nimport time,glob\nfor i in range(90):\n'
        "    fs=sorted(glob.glob('hsr2/*.json'))\n    if len(fs)>=30: break\n"
        '    time.sleep(1)\n"'
    )

    def test_파이썬_대기_루프는_막는다(self) -> None:
        result, proc = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(self.WAIT_PY))
        assert proc.returncode == 0
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "WATCH" in result["hookSpecificOutput"]["permissionDecisionReason"]

    def test_셸_while_sleep_은_막는다(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT,
                             self._bash("while ! grep -q done log.txt; do sleep 5; done"))
        assert result is not None

    def test_run_in_background_은_통과한다(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT,
                             self._bash(self.WAIT_PY, run_in_background=True))
        assert result is None

    def test_nohup_으로_떼어낸_명령은_통과한다(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT,
                             self._bash("nohup sh -c 'while true; do sleep 60; done' > o 2>&1 &"))
        assert result is None

    def test_짧은_재시도_루프는_통과한다(self) -> None:
        cmd = "python -c \"\nimport time\nfor k in range(6):\n    try: go(); break\n    except E: time.sleep(5)\n\""
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(cmd))
        assert result is None

    def test_파일로_쓰기만_하는_heredoc_안의_루프는_통과한다(self) -> None:
        cmd = "cat > w.py <<'EOF'\nimport time\nwhile True:\n    time.sleep(1800)\nEOF\npython3 -m py_compile w.py"
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(cmd))
        assert result is None

    def test_루프없는_sleep_은_통과한다(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash("sleep 2 && ls"))
        assert result is None

    def test_bash_가_아니면_통과한다(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT,
                             {"tool_name": "Read", "tool_input": {"file_path": "/x"}})
        assert result is None

    def test_막으면_가드_공통_로그를_남긴다(self, tmp_path: Path) -> None:
        run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(self.WAIT_PY), {"SCA_STATE_DIR": str(tmp_path)})
        line = json.loads((tmp_path / hookkit.GUARD_LOG_FILE).read_text(encoding="utf-8").strip())
        assert line["guard"] == "sleep_poll_guard" and line["decision"] == "deny"
        assert line["reason"] == sleep_poll_guard.REASON
