"""PreToolUse sleep_poll_guard: an in-turn sleep loop is denied."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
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

    def test_python_wait_loop_is_blocked(self) -> None:
        result, proc = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(self.WAIT_PY))
        assert proc.returncode == 0
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "WATCH" in result["hookSpecificOutput"]["permissionDecisionReason"]

    def test_blocks_shell_while_sleep(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT,
                             self._bash("while ! grep -q done log.txt; do sleep 5; done"))
        assert result is not None

    def test_run_in_background_passes_through(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT,
                             self._bash(self.WAIT_PY, run_in_background=True))
        assert result is None

    def test_command_detached_with_nohup_passes_through(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT,
                             self._bash("nohup sh -c 'while true; do sleep 60; done' > o 2>&1 &"))
        assert result is None

    def test_a_short_retry_loop_passes(self) -> None:
        cmd = "python -c \"\nimport time\nfor k in range(6):\n    try: go(); break\n    except E: time.sleep(5)\n\""
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(cmd))
        assert result is None

    def test_loop_inside_heredoc_that_only_writes_to_file_passes(self) -> None:
        cmd = "cat > w.py <<'EOF'\nimport time\nwhile True:\n    time.sleep(1800)\nEOF\npython3 -m py_compile w.py"
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(cmd))
        assert result is None

    def test_sleep_without_a_loop_passes(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash("sleep 2 && ls"))
        assert result is None

    @pytest.mark.parametrize("command", [
        "sleep 300; cat out.txt",
        "sleep 30",
        "sleep 2m && ls",
        "git push && sleep 45 && gh pr view",
        "timeout 330 sleep 120",
        "grep -q 'x' a.log; sleep 60",
        "sed -n \"$(sleep 60; echo 1)p\" a.log",
        "python3 -c 'import time; time.sleep(60)'",
    ])
    def test_long_single_sleep_is_denied_with_watch_syntax(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is not None
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert "[[WATCH:" in reason and "run_in_background" in reason

    @pytest.mark.parametrize("command", [
        "sleep 1 && ls",
        "sleep 29; ls",
        "sleep 0.5",
        "sleep 10; sleep 10",
        "git commit -m 'drop sleep 300 waits'",
        "echo 'sleep 300'",
        "grep -rn 'sleep 120' src",
        "grep -n 'a && sleep 60; gh pr checks 402' t.py && sed -i '' -e '/x && sleep 60; gh pr checks 4/d' t.py",
        "gh issue create --title 'x' --body \"- await sleep(60000) 은 거부한다\n- \\\"a\\\"; sleep 300\"",
        "cat > w.sh <<'EOF'\nsleep 300\nEOF",
        "nohup sh -c 'sleep 300; make' > o 2>&1 &",
        "python3 -c 'import time; time.sleep(5)'",
        "ls sleep300.txt",
    ])
    def test_short_or_inert_sleep_passes(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is None

    def test_long_sleep_in_background_passes(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT,
                             self._bash("sleep 300; make", run_in_background=True))
        assert result is None

    @pytest.mark.parametrize("command", [
        "for i in $(seq 1 14); do [ -s done.txt ] && break; sleep 15; done; cat done.txt",
        "for i in 1 2 3 4 5 6 7 8; do curl -s $U | grep -q ready && break; sleep 15; done",
        "for i in $(seq 1 8); do sleep 10; curl -s $U | grep -q ready && break; done",
        "gh pr view 3\nfor i in {1..5}; do sleep 25; if grep -q exit= a.log; then break; fi; done",
        "for i in 1 2 3 4; do test -f done && break; sleep 1m; done",
        "for i in $(seq 1 8); do [ -s d ] && break; sleep 15; done; nohup sh run.sh > o 2>&1 &",
        "python3 -c 'import time\nfor i in range(8):\n    if ready(): break\n    time.sleep(15)'",
    ])
    def test_counted_loop_with_a_long_total_wait_is_denied(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecisionReason"].startswith(sleep_poll_guard.REASON)

    @pytest.mark.parametrize("command", [
        "for i in 1 2 3; do curl -s $U && break; sleep 9; done",
        "for i in $(seq 1 10); do adb shell getprop x && break; sleep 2; done",
        "for p in personal team; do python3 run.py $p; sleep 20; done",
        "nohup sh -c 'for i in $(seq 1 8); do sleep 15; done' > o 2>&1 &",
        "cat > w.sh <<'EOF'\nfor i in 1 2 3 4 5; do sleep 25; done\nEOF",
        "for i in 1 2 3 4 5 6 7 8; do echo $i; done; sleep 5",
        "ls | while read -r f; do echo $f; done; sleep 4; cat out",
        "for i in $(seq 40); do echo $i; done; sleep 4",
    ])
    def test_short_total_wait_or_item_pacing_passes(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is None

    @pytest.mark.parametrize("command", [
        ("python3 - <<'E'\nfrom pathlib import Path\nPath('c.py').write_text('''\nimport time\n"
         "for _ in range(20):\n    time.sleep(2)\n''')\nE"),
        "cd ~/x && uv run python - <<'E'\ns = 'for _ in range(20):\\n    time.sleep(2)'\nprint('한글', s)\nE",
        "python3 <<EOF\n# 주석\nnew = \"\"\"\ntime.sleep(60)\n\"\"\"\nEOF",
    ])
    def test_sleep_code_held_in_a_python_string_passes(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is None

    @pytest.mark.parametrize("command", [
        "python3 - <<'E'\nimport time\nprint('대기')\nfor _ in range(20):\n    time.sleep(2)\nE",
        "python3 - <<'E'\nimport time\nwhile not ready('한글'): time.sleep(5)\nE",
        "python3 - <<'E'\nimport time; x = '긴 대기'; time.sleep(60)\nE",
        "python3 - <<'E'\nimport os, time\nfor i in range(40):\n    os.wait(); time.sleep(3)\nE",
    ])
    def test_python_heredoc_that_really_sleeps_is_denied(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is not None

    def test_non_bash_passes(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT,
                             {"tool_name": "Read", "tool_input": {"file_path": "/x"}})
        assert result is None

    def test_blocking_leaves_the_guard_common_log(self, tmp_path: Path) -> None:
        run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(self.WAIT_PY), {"SCA_STATE_DIR": str(tmp_path)})
        line = json.loads((tmp_path / hookkit.GUARD_LOG_FILE).read_text(encoding="utf-8").strip())
        assert line["guard"] == "sleep_poll_guard" and line["decision"] == "deny"
        assert line["reason"] == sleep_poll_guard.REASON

    SLACK_READ = "python3 -I $SCA_STATE_DIR/skills/installed/slack-read/scripts/slackread.py ws1"

    @pytest.mark.parametrize("command", [
        SLACK_READ + " ask 'question' --wait 140; date",
        SLACK_READ + " wait 1798437334.978329 --wait=120",
        "S=/skills/slack-read/scripts/slackread.py; python3 -I $S ws1 ask \"line one\nline; two\" --wait 300",
    ])
    def test_long_foreground_reply_wait_is_denied(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is not None
        assert "WATCH" in result["hookSpecificOutput"]["permissionDecisionReason"]

    @pytest.mark.parametrize("command", [
        SLACK_READ + " ask 'question' --wait 90",
        SLACK_READ + " wait 1798437334.978329",
        SLACK_READ + " ask 'what does --wait 300 do'",
        "grep -n -- '--wait 300' skills/slack-read/scripts/slackread.py",
        "nohup " + SLACK_READ + " wait 1798437334.978329 --wait 600 > out 2>&1 &",
        "other-tool --wait 300",
    ])
    def test_short_or_detached_reply_wait_passes(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is None

    def test_background_reply_wait_passes(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT,
                             self._bash(self.SLACK_READ + " wait 1.2 --wait 600", run_in_background=True))
        assert result is None

    def test_foreground_pr_checks_watch_is_denied_with_auto_merge_hint(self) -> None:
        cmd = "cd /tmp/wt && timeout 330 gh pr checks 395 --watch 2>&1 | tail -8"
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(cmd))
        assert result is not None
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert "--auto" in reason

    def test_foreground_run_watch_is_denied(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash("gh run watch 123 --exit-status"))
        assert result is not None

    def test_one_shot_pr_checks_passes(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash("gh pr checks 395 --required"))
        assert result is None

    def test_pr_checks_watch_in_background_passes(self) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT,
                             self._bash("gh pr checks 395 --watch", run_in_background=True))
        assert result is None

    def test_watch_word_in_a_commit_message_passes(self) -> None:
        cmd = "git commit -m 'deny gh pr checks --watch in turn'"
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(cmd))
        assert result is None

    @pytest.mark.parametrize("command", [
        "nohup gh run watch 123",
        "bash -c 'gh run watch 123'",
        "echo $(gh pr checks 395 --watch)",
        "gh -R example/x pr checks 3 --watch",
        "gh --repo example/x run watch 9",
    ])
    def test_ci_watch_variants_are_denied(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is not None

    @pytest.mark.parametrize("command", [
        "gh run watch 123 &",
        "nohup gh pr checks 3 --watch > o 2>&1 &",
        "cat > note.md <<'EOF'\ngh pr checks 3 --watch\nEOF",
        "gh pr checks 3 --watch=false",
        "gh run watch --help",
        "echo 'gh run watch 1'",
    ])
    def test_ci_watch_non_waits_pass(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is None

    @pytest.mark.parametrize("command", [
        "sleep 20; gh pr checks 3; gh pr merge 3 --squash",
        "sleep 20; gh pr checks 3 > out.txt",
        "sleep 20; gh pr checks 3; echo $(gh pr merge 3)",
        "sleep 20; gh pr checks 3; sleep 20; cat out.txt",
        "sleep 20; for n in 3 4; do gh pr view $n | cat; gh pr checks $n; done",
        "sleep 15 && H=$(git rev-parse HEAD); gh run view 9",
        "cat > w.sh <<'E'\nsleep 25; gh pr checks 3\nE\nbash w.sh",
    ])
    def test_sleep_before_a_ci_query_is_denied(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is not None
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert "--auto" in reason and "sleep" in reason

    @pytest.mark.parametrize(("command", "changed"), [
        ("gh pr create --fill; sleep 25; gh pr checks fix/x -R example/x",
         "gh pr create --fill; sleep 0; gh pr checks fix/x -R example/x"),
        ("sleep 60; gh pr checks 3 | cut -f1,2; cat out.txt; date +%T",
         "sleep 0; gh pr checks 3 | cut -f1,2; cat out.txt; date +%T"),
        ("sleep 20; cd /tmp/wt && date '+%T' && gh pr view 3 --json state && gh pr checks 3",
         "sleep 0; cd /tmp/wt && date '+%T' && gh pr view 3 --json state && gh pr checks 3"),
        ("R=example/x\nsleep 10\ngh run list -R $R --limit 2", "R=example/x\nsleep 0\ngh run list -R $R --limit 2"),
    ])
    def test_sleep_before_a_read_only_ci_query_is_dropped(self, command: str, changed: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command, description="d"))
        assert result is not None
        output = result["hookSpecificOutput"]
        assert "permissionDecision" not in output
        assert output["updatedInput"] == {"command": changed, "description": "d"}
        assert "WATCH" in output["additionalContext"]

    @pytest.mark.parametrize(("milliseconds", "denied"), [(3000, False), (60000, True)])
    def test_javascript_sleep_is_read_as_milliseconds(self, milliseconds: int, denied: bool) -> None:
        command = f"node -e 'await sleep({milliseconds})'"
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert (result is not None) is denied

    @pytest.mark.parametrize("command", [
        "gh pr create --fill\nfor i in 1 2 3 4 5 6 7 8; do sleep 12; gh pr checks | grep -q pass && break; done",
        "for i in 1 2 3 4 5 6 7 8; do sleep 6; gh pr checks feat/x | head -3; done",
        "until gh run view 9 | grep -q completed; do sleep 5; done",
    ])
    def test_every_ci_wait_gets_the_ci_reason(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is not None
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert reason.startswith(sleep_poll_guard.CI_WATCH_REASON)

    @pytest.mark.parametrize("command", [
        "while ! test -f x; do for f in a b; do echo $f; done; sleep 5; done",
        "while true; do echo done; sleep 5; done",
        "until [ -s x ]\ndo\n  sleep 5\ndone",
    ])
    def test_sleep_inside_the_loop_body_is_denied(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is not None

    def test_wait_loop_without_a_ci_query_keeps_the_loop_reason(self) -> None:
        command = "git commit -m 'gh pr checks'; while ! test -f done; do sleep 5; done"
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecisionReason"].startswith(sleep_poll_guard.REASON)

    @pytest.mark.parametrize("command", [
        "sleep 55; date; cat job.out",
        "for i in 1 2 3 4; do [ -s job.out ] && break; sleep 25; done; date",
    ])
    def test_a_denied_wait_says_not_to_retry_with_a_shorter_sleep(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is not None
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert sleep_poll_guard.NO_SHORTER_SLEEP in reason
        assert str(sleep_poll_guard.LONG_SLEEP_SECONDS) not in reason

    def test_ci_reason_covers_repos_without_required_checks_and_subagents(self) -> None:
        assert "필수 검사가 없는" in sleep_poll_guard.CI_WATCH_REASON
        assert "하위 에이전트" in sleep_poll_guard.CI_WATCH_REASON

    @pytest.mark.parametrize("command", [
        "sleep 5; gh pr checks 3",
        "gh pr checks 3; sleep 20; curl -s localhost",
        "sleep 20; curl -s localhost; gh pr checks 3",
        "sleep 20; gh pr view 3 --json mergeable",
        "nohup sh -c 'sleep 20; gh pr checks 3' > o 2>&1 &",
        "(sleep 20; gh pr checks 3) > o 2>&1 &",
        "git commit -m 'drop sleep 25; gh pr checks 3'",
        "cat > w.sh <<'E'\nsleep 25; gh pr checks 3\nE",
    ])
    def test_sleep_that_does_not_wait_for_ci_passes(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is None

    LAND_LOOP = "for i in 1 2 3 4 5 6 7 8; do gh pr checks $1 && break; sleep 5; done"

    @pytest.mark.parametrize("command", [
        f"cat > /tmp/w/land.sh <<'E'\n{LAND_LOOP}\nE\ncd /repo; bash /tmp/w/land.sh 26\ngit status",
        f"cat <<'E' > /tmp/w/land.sh\n{LAND_LOOP}\nE\ncd /tmp/w && bash -o pipefail land.sh 26 2>&1 | tail -3",
        f"tee land.sh <<'E' >/dev/null\n{LAND_LOOP}\nE\nchmod +x land.sh && ./land.sh 26",
        "cat > w.sh <<'E'\nwhile ! test -f done; do sleep 5; done\nE\ntimeout 100 sh w.sh",
        "cat > w.sh <<'E'\ngh pr checks 3 --watch\nE\nbash w.sh",
        "cat > w.sh <<'E'\nsleep 60\nE\nbash w.sh",
    ])
    def test_wait_in_a_script_written_and_run_by_the_command_is_denied(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is not None

    @pytest.mark.parametrize("command", [
        f"cat > land.sh <<'E'\n{LAND_LOOP}\nE\nchmod +x land.sh; bash -n other.sh",
        f"cat > land.sh <<'E'\n{LAND_LOOP}\nE\nbash land.sh 26 > o 2>&1 &",
        f"cat > land.sh <<'E'\n{LAND_LOOP}\nE\nnohup sh -c 'bash -o pipefail \"land.sh\"' > o 2>&1 &",
        f"cat > land.sh <<'E'\n{LAND_LOOP}\nE\ngit add land.sh && cat land.sh",
        f"cat > land.sh <<'E'\n{LAND_LOOP}\nE\nbash -n land.sh && echo ok",
        "cat > w.py <<'E'\nimport time\nwhile work():\n    time.sleep(1)\nE\npython3 w.py",
        "cat > w.sh <<'E'\nfor i in 1 2 3; do curl -s localhost && break; sleep 2; done\nE\nbash w.sh",
    ])
    def test_script_that_does_not_hold_the_turn_passes(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is None

    @pytest.mark.parametrize(("command", "rule"), [
        ("gh pr checks 3 --watch", "ci_wait"),
        ("sleep 25; date; gh pr checks 3; gh pr merge 3", "ci_wait"),
        ("for i in 1 2 3 4 5 6 7; do gh pr checks 3 && break; sleep 8; done", "ci_wait"),
        ("(npm ci >o 2>&1 &); while pgrep -f 'npm ci' >/dev/null; do sleep 1; done; npm test", "wait_loop"),
        ("for i in 1 2 3 4 5 6; do grep -l quick d.json && break; sleep 8; done", "wait_loop"),
        ("sleep 60", "long_sleep"),
    ])
    def test_a_deny_logs_the_rule_id(self, tmp_path: Path, command: str, rule: str) -> None:
        run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command), {"SCA_STATE_DIR": str(tmp_path)})
        line = json.loads((tmp_path / hookkit.GUARD_LOG_FILE).read_text(encoding="utf-8").strip())
        assert line["rule_id"] == rule

    @pytest.mark.parametrize("command", [
        "npm ci && npm test",
        "npm ci > o 2>&1 & p=$!; git status; wait $p && npm test",
        'node browser.mjs wait --text "완료" --timeout 30000',
        "curl -s --retry 20 --retry-connrefused --retry-delay 1 http://127.0.0.1:4317",
    ])
    def test_the_alternatives_named_in_the_loop_reason_pass(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is None

    @pytest.mark.parametrize("command", [
        "sleep 26; xcrun simctl io booted screenshot a.png; sleep 14; xcrun simctl io booted screenshot b.png",
        "sleep 29; sleep 29; tail -4 out.txt; pgrep -f measure.py",
    ])
    def test_sleeps_that_add_up_to_a_long_wait_in_one_command_are_denied(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is not None
        assert "긴 대기 차단" in result["hookSpecificOutput"]["permissionDecisionReason"]

    @pytest.mark.parametrize("command", [
        "sleep 12; xcrun simctl io booted screenshot a.png; sleep 10; xcrun simctl io booted screenshot b.png",
        "open_app; sleep 9; tap; sleep 9; tap; sleep 9; tap; sleep 9; shot",
        "(sleep 26; shot a.png; sleep 14; shot b.png) > o 2>&1 & git status",
        "cat > cap.sh <<'E'\nsleep 26; shot a.png; sleep 14; shot b.png\nE\nnohup bash cap.sh > o 2>&1 &",
        "git commit -m 'sleep 26; shot; sleep 14; shot'",
    ])
    def test_short_or_detached_sleeps_in_one_command_pass(self, command: str) -> None:
        result, _ = run_hook(sleep_poll_guard.HOOK_SCRIPT, self._bash(command))
        assert result is None


def _judge(command: str) -> hookkit.GuardResult | None:
    return sleep_poll_guard.check(hookkit.Call({"tool_name": "Bash", "tool_input": {"command": command}}, {}))


@pytest.mark.parametrize("command", [
    "for i in 1 2 3 4; do curl --max-time 25 http://10.255.255.1/ ; grep -q DONE out.txt && break; done; cat out.txt",
    "curl -m 40 http://192.0.2.1; cat out.txt",
    "curl -s http://203.0.113.9/ --connect-timeout=20; ls; curl -s --max-time 20 https://198.51.100.7/",
])
def test_a_request_to_an_address_that_never_answers_is_a_sleep(command: str) -> None:
    result = _judge(command)

    assert result is not None and result.deny is not None
    assert "응답하지 않는 주소" in result.deny


@pytest.mark.parametrize("command", [
    "curl -s --max-time 5 http://192.0.2.1/; echo $?",
    "curl -s --max-time 60 http://10.0.0.5/health",
    "nohup sh -c 'curl --max-time 90 http://10.255.255.1/' > out 2>&1 &",
])
def test_a_real_request_or_a_short_timeout_check_passes(command: str) -> None:
    assert _judge(command) is None
