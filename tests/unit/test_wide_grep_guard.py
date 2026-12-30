"""PreToolUse wide_grep_guard: a recursive grep over a whole log root is denied."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from hook_support import run_hook

from slack_cli_agent.guard.pretool import wide_grep_guard


def _bash(command: str, state_dir: Path, **extra: Any) -> tuple[dict[str, Any], dict[str, str]]:
    payload = {"tool_name": "Bash", "session_id": "wg", "tool_input": {"command": command, **extra}}
    return payload, {"SCA_STATE_DIR": str(state_dir), "HOME": str(state_dir.parent),
                     "TMPDIR": str(state_dir / "tmp")}


PROJECT_FIND = "find ~/.claude/projects/-Users-Shared-bot-work"


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    path = tmp_path / ".bot"
    path.mkdir()
    (tmp_path / ".claude" / "projects" / "-Users-Shared-bot-work").mkdir(parents=True)
    return path


@pytest.mark.parametrize("template", [
    "timeout 60 grep -rIl -i -E listen {state}/logs {state} 2>/dev/null | head",
    "grep -rl x {state}/",
    "grep --recursive x {state}",
    "rg -l x {state}",
    "cd /tmp && grep -rIl x ~/.claude/projects/-Users-Shared-bot-work | head",
    "grep -R x ~/.claude/projects",
    "D={state}; T=$(mktemp -d); rg -il --glob '*.jsonl' x \"$D\" > \"$T/m.txt\"",
    'export D="$HOME/.claude/projects"; grep -rl x "${{D}}"',
    "grep -rl x $HOME/.claude/projects/-Users-Shared-bot-work",
    "D={state}; (cd \"$D\" && rg -il x --glob '*.jsonl' . | wc -l)",
    "D={state}; echo \"n: $(cd \"$D\" && rg -l x . | wc -l)\"",
    "X=#; echo $X; rg -l x {state}",
    "D=~/.claude/projects/-Users-Shared-bot-work; grep -il -- 'mckinsey' \"$D\"/*.jsonl | wc -l",
    "D=~/.claude/projects/-Users-Shared-bot-work; cd \"$D\" && timeout 60 grep -l x *.jsonl",
    "grep -c x ~/.claude/projects/-Users-Shared-bot-work/*/subagents/*.jsonl",
    "grep -l x ~/.claude/projects/*/*.jsonl",
    "find ~/.claude/projects/-Users-Shared-bot-work -name '*.jsonl' -exec grep -l x {{}} +",
    "grep -l x ~/.claude/projects/-Users-Shared-bot-work/4*.jsonl",
    "grep -l x ~/.claude/projects/-Users-Shared-bot-work/agent-ab*.jsonl",
    "find ~/.claude/projects/* -name '*.jsonl' -exec grep -l x {{}} +",
    "find -L ~/.claude/projects -name '*.jsonl' -exec grep -l x {{}} +",
    "find ~/.claude/projects -exec env grep -l x {{}} +",
    "find ~/.claude/projects -exec sh -c 'grep -l x \"$@\"' sh {{}} +",
    "find ~/.claude/projects/-Users-Shared-bot-work -maxdepth 1 -name '*.jsonl' -exec grep -l x {{}} +",
    "find ~/.claude/projects/-Users-Shared-bot-work -name '*.json' -exec grep -l x {{}} +",
    "find ~/.claude/projects/-Users-Shared-bot-work -maxdepth 1 -name '*.json' -o -type f -exec grep -l x {{}} +",
    "find ~/.claude/projects/-Users-Shared-bot-work -maxdepth 1 ! -name '*.json' -exec grep -l x {{}} +",
    PROJECT_FIND + " -maxdepth 1 -name '*.json' -exec grep -l x {{}} ~/.claude/projects/*/*.jsonl \\;",
    "find ~/.claude/projects/-Users-Shared-bot-work -maxdepth 1 -name '*.json' -exec grep -rl x {{}} +",
    PROJECT_FIND + " -maxdepth 1 -name '*.json' -exec sh -c 'grep -l x *.jsonl' {{}} \\;",
    "find ~ -maxdepth 1 -name '*.json' -exec grep -l x {{}} +",
    "grep -efoo ~/.claude/projects/*/*.jsonl",
    "grep -ilfpatterns ~/.claude/projects/*/*.jsonl",
    "grep -rl x /tmp /private/tmp 2>/dev/null",
    "grep -rl --include='*' x \"$TMPDIR\" 2>/dev/null",
    "cd ~ && grep -rIl x . | head",
    "find / -name rrn_scan.py -not -path '*/node_modules/*' 2>/dev/null | head",
    "find ~ -name '*.md' | head",
    "find / -maxdepth 5 -name x",
])
def test_recursive_grep_over_a_log_root_is_denied(template: str, state_dir: Path) -> None:
    payload, env = _bash(template.format(state=state_dir), state_dir)
    result, proc = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env=env)
    assert proc.returncode == 0
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("template", [
    "grep -rl x {state}/logs",
    "grep -n x {state}/audit.jsonl",
    "grep -l x {state}/*.json",
    "grep -l x ~/.claude/projects/-Users-Shared-bot-work/abc/subagents/*.jsonl",
    "find ~/.claude/projects/-Users-Shared-bot-work -name '*.jsonl' -mmin -5",
    "grep -l x ~/.claude/projects/-Users-Shared-bot-work/abc.jsonl",
    "grep -l x ~/.claude/projects/-Users-Shared-bot-work/*.plan.json",
    "grep -l x ~/.claude/projects/-Users-Shared-bot-work/*.plan.*",
    "cd ~/.claude/projects/-Users-Shared-bot-work; grep -l x b7930e68*.jsonl e3d5333b*.jsonl",
    "find ~/.claude/projects/-Users-Shared-bot-work -maxdepth 1 -type f -name 'audit.jsonl' -exec grep -l x {{}} +",
    "find ~/.claude/projects -maxdepth 0 -exec grep -l x {{}} +",
    PROJECT_FIND + " -maxdepth 1 -name '*.plan.steps.json' -mtime -1 -exec grep -lE 'x|y' {{}} \\;",
    "grep -e x -A 2 {state}/audit.jsonl",
    "rg x ~/.claude/projects/-Users-Shared-bot-work/abc.jsonl",
    "grep -r x src tests",
    "echo 'grep -r x {state}'",
    "cat > note.md <<'EOF'\ngrep -r x {state}\nEOF",
    'D={state}/logs; grep -rl x "$D"',
    'grep -rl x "$UNSET_DIR"',
    'D={state}; cd "$D" && F=$(ls -t *.jsonl | head -1); rg -m1 -o x "$F"',
    'rg -l x "$D"; D={state}',
    "X='foo; rg -l x {state}'; echo $X",
    "find / -maxdepth 1 -name x",
    "find ~/Jobs -name '*.md'",
    "grep -rl x /tmp/scratch",
    "find /tmp -maxdepth 5 -name subs.txt",
    "ssh -o BatchMode=yes host 'bash -c \"find / -type d -name profiles | head\"'",
])
def test_narrow_or_inert_commands_pass(template: str, state_dir: Path) -> None:
    payload, env = _bash(template.format(state=state_dir), state_dir)
    result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env=env)
    assert result is None


def test_non_bash_tool_passes(state_dir: Path) -> None:
    payload = {"tool_name": "Grep", "session_id": "wg", "tool_input": {"pattern": "x", "path": str(state_dir)}}
    result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env={"SCA_STATE_DIR": str(state_dir)})
    assert result is None


@pytest.mark.parametrize("template", [
    "cd {state} && grep -r x .",
    "find {state} -name '*.log' | xargs grep -l x",
])
def test_review_bypasses_are_denied(template: str, state_dir: Path) -> None:
    payload, env = _bash(template.format(state=state_dir), state_dir)
    result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env=env)
    assert result is not None


@pytest.mark.parametrize("template", [
    "grep -r -e {state} /tmp/scratch",
    "rg {state} /tmp/scratch",
    "grep -r --include {state} x /tmp/scratch",
    "grep -r x ~/.claude/projects/no-such-file.jsonl",
    "find {state}/logs -name '*.log' | xargs grep -l x",
])
def test_option_values_and_files_are_not_roots(template: str, state_dir: Path) -> None:
    payload, env = _bash(template.format(state=state_dir), state_dir)
    result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env=env)
    assert result is None


@pytest.fixture
def crowded(tmp_path: Path) -> Path:
    root = tmp_path / "tasks"
    for index in range(wide_grep_guard.CROWDED_SUBDIRS + 1):
        (root / f"job{index}").mkdir(parents=True)
    return root


@pytest.mark.parametrize("template", [
    "ls {root}; grep -rIl -i x {root} --exclude-dir=node_modules | head",
    "grep -rlE 'a|b' src {root} --include='*.md' 2>/dev/null",
    "cd {root} && grep -r x .",
    "rg -l x {root}",
])
def test_recursive_grep_over_many_subfolders_is_denied(template: str, crowded: Path, state_dir: Path) -> None:
    payload, env = _bash(template.format(root=crowded), state_dir)
    result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env=env)
    assert result is not None
    assert str(crowded.resolve()) in result["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(("template", "extra"), [
    ("grep -rl x {root}/job1 {root}/job2", {}),
    ("grep -l x {root}/notes.md", {}),
    ("find {root} -maxdepth 2 -name '*.md'", {}),
    ("find {root}/job1 -name '*.md'", {}),
    ("find {root} -name '*.md'", {"run_in_background": True}),
    ("grep -rl x {root}", {"run_in_background": True}),
])
def test_searches_that_stay_allowed_over_many_subfolders(
    template: str, extra: dict[str, Any], crowded: Path, state_dir: Path,
) -> None:
    payload, env = _bash(template.format(root=crowded), state_dir, **extra)
    result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env=env)
    assert result is None


@pytest.mark.parametrize("template", [
    "find {root} -name '*.md'",
    "find {root} -maxdepth 4 -iname '*job*' -not -path '*/node_modules/*'",
    "ls; for d in $(find {root} -maxdepth 3 -type d); do echo $d; done",
    "find {root}/job1 {root} -type f -newer /etc/hosts 2>/dev/null | head",
])
def test_deep_find_over_many_subfolders_is_denied(template: str, crowded: Path, state_dir: Path) -> None:
    payload, env = _bash(template.format(root=crowded), state_dir)
    result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env=env)
    assert result is not None
    assert str(crowded.resolve()) in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_find_over_crowded_temp_and_session_trees_passes(crowded: Path, state_dir: Path) -> None:
    session = state_dir.parent / ".claude" / "projects" / "-Users-Shared-bot-work"
    for index in range(wide_grep_guard.CROWDED_SUBDIRS + 1):
        (session / f"session{index}").mkdir()
    for root, temp_dir in ((session, state_dir / "tmp"), (crowded, crowded)):
        payload, env = _bash(f"find {root} -name '*.jsonl'", state_dir)
        result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env={**env, "TMPDIR": str(temp_dir)})
        assert result is None


@pytest.mark.parametrize("template", [
    "date; du -sh {root} 2>/dev/null",
    "du -sh {root}/job1 {root}/* 2>/dev/null | sort -rh | head -25",
    "du -xk -d 1 {root} | sort -rn",
    "cd {root} && du -sk */ | sort -rn",
    "cd {root}; du -sh",
    "cd {root}; for d in */; do echo \"$(nice -n 10 du -sk \"$d\" 2>/dev/null | cut -f1) $d\"; done | sort -rn",
])
def test_foreground_du_over_many_subfolders_is_denied(template: str, crowded: Path, state_dir: Path) -> None:
    payload, env = _bash(template.format(root=crowded), state_dir)
    result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env=env)
    assert result is not None
    assert str(crowded.resolve()) in result["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(("template", "extra"), [
    ("du -sh {root}/job1 {root}/job2", {}),
    ("du -sh {root}/job1*/target", {}),
    ("du -sh {root}/job1/*", {}),
    ("cd {root}; for d in job1 job2; do du -sh $d; done", {}),
    ("find {root}/job1 -type f -print0 | xargs -0 du -sk", {}),
    ("cat > /tmp/run.sh <<'EOF'\ndu -sh {root}\nEOF\nnohup sh -c 'bash /tmp/run.sh' > /tmp/run.out 2>&1 &", {}),
    ("du -sh {root}", {"run_in_background": True}),
])
def test_du_that_stays_allowed(
    template: str, extra: dict[str, Any], crowded: Path, state_dir: Path,
) -> None:
    payload, env = _bash(template.format(root=crowded), state_dir, **extra)
    result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env=env)
    assert result is None


def test_du_by_a_worker_or_over_dependencies_passes(crowded: Path, state_dir: Path) -> None:
    payload, env = _bash(f"du -sh {crowded}", state_dir)
    result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, {**payload, "agent_id": "a1"}, env=env)
    assert result is None
    modules = crowded.rename(crowded.parent / "node_modules")
    payload, env = _bash(f"du -sh {modules}", state_dir)
    result, _ = run_hook(wide_grep_guard.HOOK_SCRIPT, payload, env=env)
    assert result is None
