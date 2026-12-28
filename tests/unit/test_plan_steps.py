"""guard/plan_steps: step ledger, approval gate, replan cap."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from slack_cli_agent.guard import payment_config, plan_steps
from slack_cli_agent.observability import progress_hook
from slack_cli_agent.observability.progress import ProgressLogReader

RAW = [
    {"do": "상품 페이지 열기", "tool": "browser", "approval": False},
    {"do": "수량 2 입력", "tool": "browser", "approval": False},
    {"do": "결제하기 클릭", "tool": "browser", "approval": True},
]


def _ledger(tmp_path: Path, turn: str = "C1:1.0") -> Path:
    transcript = str(tmp_path / "s.jsonl")
    path = plan_steps.ledger_path(transcript)
    plan_steps.create(path, plan_steps.clean_steps(RAW), request="상품권 2장 구매", turn=turn, skills=[])
    return path


def test_start_that_skips_order_is_rejected(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    code, out = plan_steps.run_command(path, ["start", "2"])
    assert code == 3 and "1단계가 끝나지 않았다" in out


def test_approval_step_does_not_start_without_approval(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    code, out = plan_steps.run_command(path, ["start", "3"])
    assert code == 3 and "승인" in out


def test_planned_turn_and_non_owner_turn_cannot_approve(tmp_path: Path) -> None:
    path = _ledger(tmp_path, turn="C1:1.0")
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    same = plan_steps.run_command(path, ["approve"], {"TURN_ID": "C1:1.0", "TURN_TIER": "owner"})
    other = plan_steps.run_command(path, ["approve"], {"TURN_ID": "C1:2.0", "TURN_TIER": "member"})
    ok = plan_steps.run_command(path, ["approve"], {"TURN_ID": "C1:2.0", "TURN_TIER": "owner"})
    assert same[0] == 3 and other[0] == 3 and ok[0] == 0
    assert plan_steps.run_command(path, ["start", "3"])[0] == 0


def test_gate_blocks_write_tool_before_approval_step_on_planned_turn(tmp_path: Path) -> None:
    path = _ledger(tmp_path, turn="C1:1.0")
    transcript = str(path).removesuffix(".plan.steps.json")
    data = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": "node browser.mjs click e1"}}
    env = {"TURN_ID": "C1:1.0"}
    assert plan_steps.gate(data, env) == ""  # step 1 does not need approval
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    assert "승인" in plan_steps.gate(data, env)
    assert plan_steps.gate({**data, "tool_name": "Read", "tool_input": {}}, env) == ""
    assert plan_steps.gate(data, {"TURN_ID": "C1:2.0"}) == ""  # a later turn may answer or approve


def test_blocks_approved_flag_without_approval_record(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    transcript = str(path).removesuffix(".plan.steps.json")
    data = {"transcript_path": transcript, "tool_name": "Bash",
            "tool_input": {"command": "node browser.mjs click --text 결제하기 --approved"}}
    assert "--approved" in plan_steps.gate(data, {"TURN_ID": "C1:9.0"})


def test_failure_replans_and_stops_at_upper_bound(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    ledger = plan_steps.read(path)
    assert ledger is not None
    fresh = lambda _prompt: plan_steps.clean_steps([{"do": "다른 경로로 열기", "tool": "browser", "approval": False}])  # noqa: E731
    for _ in range(plan_steps.MAX_REPLANS):
        step = plan_steps.next_step(ledger)
        assert step is not None
        out = plan_steps.cmd_fail(ledger, step["n"], "404", replanner=fresh)
        assert "다시 계획" in out and ledger["status"] == "active"
    step = plan_steps.next_step(ledger)
    assert step is not None
    out = plan_steps.cmd_fail(ledger, step["n"], "404", replanner=fresh)
    assert "상한" in out and ledger["status"] == "halted"


def test_the_progress_display_shows_the_step_being_executed(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    plan_steps.run_command(path, ["start", "1"])
    log = tmp_path / "progress.log"
    transcript = str(path).removesuffix(".plan.steps.json")
    progress_hook.record(log, json.dumps({"tool_name": "Bash", "transcript_path": transcript}))
    assert ProgressLogReader().read_new_labels(log) == ["1/3 상품 페이지 열기"]


def test_executor_is_called_before_approve_to_record_it(tmp_path: Path) -> None:
    path = _ledger(tmp_path, turn="C1:1.0")
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    transcript = str(path).removesuffix(".plan.steps.json")
    call = {"transcript_path": transcript, "tool_name": "Agent", "tool_input": {"subagent_type": "executor"}}
    later = {"TURN_ID": "C1:2.0", "TURN_TIER": "owner"}
    assert plan_steps.gate(call, later) == ""
    approve = {"transcript_path": transcript, "tool_name": "Bash", "agent_id": "a1",
               "tool_input": {"command": f"{plan_steps.command_prefix(path)} approve"}}
    assert plan_steps.gate(approve, later) == ""
    lookup = {**call, "tool_input": {"subagent_type": "lookup"}}
    assert plan_steps.gate(lookup, later) == ""


def test_done_without_start_is_rejected(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    code, out = plan_steps.run_command(path, ["done", "1"])
    assert code == 3 and "start 1" in out


def test_approval_step_cannot_be_skipped_with_done(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    assert plan_steps.run_command(path, ["done", "3"])[0] == 3
    ledger = plan_steps.read(path)
    assert ledger is not None and ledger["status"] == "active"


def test_blocks_code_that_manipulates_browser_directly_when_ledger_exists(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    transcript = str(path).removesuffix(".plan.steps.json")
    env = {"TURN_ID": "C1:9.0"}
    direct = {"transcript_path": transcript, "tool_name": "Bash",
              "tool_input": {"command": "node -e \"require('playwright').chromium.connectOverCDP('http://127.0.0.1:9333')\""}}
    write = {"transcript_path": transcript, "tool_name": "Write",
             "tool_input": {"file_path": "/tmp/x.cjs", "content": "const { chromium } = require('playwright')"}}
    skill = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": "$B click e3"}}
    assert "browser.mjs" in plan_steps.gate(direct, env)
    assert "browser.mjs" in plan_steps.gate(write, env)
    assert plan_steps.gate(skill, env) == ""


def test_approved_blocked_and_approval_via_hold_even_without_ledger(tmp_path: Path) -> None:
    transcript = str(tmp_path / "s.jsonl")
    path = plan_steps.ledger_path(transcript)
    click = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": "$B click e5 --approved"}}
    assert "hold" in plan_steps.gate(click, {"TURN_ID": "C1:1.0"})
    assert plan_steps.gate({**click, "tool_input": {"command": "$B click e5"}}, {"TURN_ID": "C1:1.0"}) == ""
    code, _ = plan_steps.run_command(path, ["hold", "Finish", "클릭(주문", "확정,", "$32.39)"], {"TURN_ID": "C1:1.0"})
    assert code == 0
    assert "승인" in plan_steps.gate(click, {"TURN_ID": "C1:1.0"})
    assert plan_steps.run_command(path, ["approve"], {"TURN_ID": "C1:1.0", "TURN_TIER": "owner"})[0] == 3
    assert plan_steps.run_command(path, ["approve"], {"TURN_ID": "C1:2.0", "TURN_TIER": "owner"})[0] == 0
    assert plan_steps.gate(click, {"TURN_ID": "C1:2.0"}) == ""


def test_direct_manipulation_and_approved_blocked_even_if_ledger_stops(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    ledger = plan_steps.read(path)
    assert ledger is not None
    ledger["status"] = "halted"
    plan_steps._write(path, ledger)
    transcript = str(path).removesuffix(".plan.steps.json")
    env = {"TURN_ID": "C1:9.0"}
    run = {"transcript_path": transcript, "tool_name": "Bash",
           "tool_input": {"command": "node /tmp/x/run.mjs  # chromium.connectOverCDP('http://127.0.0.1:9333')"}}
    approved = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": "$B click e5 --approved"}}
    assert "browser.mjs" in plan_steps.gate(run, env)
    assert "hold" in plan_steps.gate(approved, env)


def test_direct_manipulation_blocked_but_lookup_and_code_edit_left_even_without_ledger(tmp_path: Path) -> None:
    transcript = str(tmp_path / "s.jsonl")
    env = {"TURN_ID": "C1:1.0"}
    run = {"transcript_path": transcript, "tool_name": "Bash",
           "tool_input": {"command": "cat > /tmp/a.mjs <<EOF\nimport playwright\nEOF\nnode /tmp/a.mjs"}}
    grep = {"transcript_path": transcript, "tool_name": "Bash",
            "tool_input": {"command": "grep -n playwright browser.mjs"}}
    edit = {"transcript_path": transcript, "tool_name": "Edit",
            "tool_input": {"file_path": "/Users/x/.asuka/skills/installed/browser/scripts/browser.mjs",
                           "new_string": "const { chromium } = require('playwright')"}}
    assert plan_steps.gate(run, env)
    assert plan_steps.gate(grep, env) == ""
    assert plan_steps.gate(edit, env) == ""


def test_command_outside_allowlist_blocked_while_ledger_runs(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    transcript = str(path).removesuffix(".plan.steps.json")
    env = {"TURN_ID": "C1:1.0"}

    def call(command: str) -> str:
        data = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": command}}
        return plan_steps.gate(data, env)

    assert call("curl -s -X POST https://httpbin.org/post --form-string custname=x")
    assert call("python3 -c 'import requests'")
    assert call("B=/Users/x/.asuka/skills/installed/browser/scripts/browser.mjs; $B click e3") == ""
    assert call("/Users/x/.asuka/skills/installed/vault/scripts/vault.sh has asuka/pw; echo rc=$?") == ""
    assert call("$B snapshot | head -20") == ""
    write = {"transcript_path": transcript, "tool_name": "Write",
             "tool_input": {"file_path": "/tmp/a.sh", "content": "x"}}
    assert plan_steps.gate(write, env)
    agent = {"transcript_path": transcript, "tool_name": "Agent", "tool_input": {"subagent_type": "executor"}}
    assert plan_steps.gate(agent, env) == ""


def test_other_request_turn_while_awaiting_approval_does_not_apply_allowlist(tmp_path: Path) -> None:
    path = _ledger(tmp_path, turn="C1:1.0")
    transcript = str(path).removesuffix(".plan.steps.json")
    data = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": "curl -s https://x.example"}}
    assert plan_steps.gate(data, {"TURN_ID": "C1:1.0"})
    assert plan_steps.gate(data, {"TURN_ID": "C1:2.0"}) == ""


def test_a_direct_script_split_into_save_and_execute_is_also_blocked(tmp_path: Path) -> None:
    transcript = str(tmp_path / "s.jsonl")
    env = {"TURN_ID": "C1:1.0"}
    script = tmp_path / "run.mjs"
    body = "const { chromium } = require('playwright'); await chromium.connectOverCDP('http://127.0.0.1:9333')"
    save = {"transcript_path": transcript, "tool_name": "Bash",
            "tool_input": {"command": f"cat > {script} <<'EOF'\n{body}\nEOF"}}
    assert plan_steps.gate(save, env)
    script.write_text(body, encoding="utf-8")
    run = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": f"node {script}"}}
    assert plan_steps.gate(run, env)
    plain = tmp_path / "ok.py"
    plain.write_text("print(1)", encoding="utf-8")
    assert plan_steps.gate({**run, "tool_input": {"command": f"python3 {plain}"}}, env) == ""


def _gate_bash(tmp_path: Path, command: str, turn: str = "C1:1.0", tool: str = "Bash", **extra: object) -> str:
    path = _ledger(tmp_path)
    transcript = str(path).removesuffix(".plan.steps.json")
    tool_input = {"command": command} if tool == "Bash" else dict(extra)
    data = {"transcript_path": transcript, "tool_name": tool, "tool_input": tool_input}
    return plan_steps.gate(data, {"TURN_ID": turn})


def test_approved_word_in_commit_message_is_not_an_approval_click() -> None:
    assert not plan_steps._approved_click('git commit -m "browser: --approved 플래그 설명"')
    assert not plan_steps._approved_click("git commit -m 'fix browser approve gate'")
    assert not plan_steps._approved_click("cat > /tmp/n <<'EOF'\n$B click --approved\nEOF")


def test_actual_approved_click_is_still_approval_click() -> None:
    assert plan_steps._approved_click("$B click e5 --approved")
    assert plan_steps._approved_click("git status; $B click e5 --approved")
    assert plan_steps._approved_click("bash -c '$B click e5 --approved'")


def test_9333_in_port_and_path_is_not_direct_manipulation(tmp_path: Path) -> None:
    transcript = str(tmp_path / "s.jsonl")
    env = {"TURN_ID": "C1:1.0"}
    for command in (
        "ls /tmp/19333 > /tmp/o",
        "python3 - <<'EOF' > /tmp/o\nimport json\nopen('/x/sessions/9333-ab.jsonl').read()\nEOF",
    ):
        data = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": command}}
        assert plan_steps.gate(data, env) == ""


def test_merging_stderr_is_a_lookup_not_a_file_write_so_it_passes(tmp_path: Path) -> None:
    transcript = str(tmp_path / "s.jsonl")
    env = {"TURN_ID": "C1:1.0"}
    for command in (
        "lsof -nP -iTCP:9333 -sTCP:LISTEN 2>&1 | head -3; ls skills/browser/references",
        "grep -n playwright SKILL.md 2>&1 | head -3",
        "ls /x/playwright >/dev/null 2>&1",
    ):
        data = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": command}}
        assert plan_steps.gate(data, env) == "", command
    blocked = "echo \"require('playwright')\" > /tmp/a.js"
    data = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": blocked}}
    assert "browser.mjs" in plan_steps.gate(data, env)


def test_a_note_that_only_names_a_library_and_an_aggregation_script_pass(tmp_path: Path) -> None:
    transcript = str(tmp_path / "s.jsonl")
    env = {"TURN_ID": "C1:1.0"}
    memo = ("browser 스킬에 pdf 명령이 없어 Chrome·playwright 를 직접 찾았고 가드가 막았음.\n"
            "HTML→PDF 는 `$B open file:///x.html` 뒤 `$B pdf <경로>` 다. require('playwright') 는 쓰지 않는다")
    write = {"transcript_path": transcript, "tool_name": "Write",
             "tool_input": {"file_path": "/Users/x/.shinji/memory/feedback-skill.md", "content": memo}}
    assert plan_steps.gate(write, env) == ""
    scan = "python3 - <<'EOF' > /tmp/o\nkeys = ['playwright', 'chrome', 'puppeteer']\nprint(keys)\nEOF"
    data = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": scan}}
    assert plan_steps.gate(data, env) == ""


def test_library_written_as_code_stays_blocked(tmp_path: Path) -> None:
    transcript = str(tmp_path / "s.jsonl")
    env = {"TURN_ID": "C1:1.0"}
    for content in (
        "from playwright.sync_api import sync_playwright",
        "import { chromium } from 'playwright'",
        "import puppeteer from \"puppeteer\"",
        "const b = await chromium.launch()",
    ):
        write = {"transcript_path": transcript, "tool_name": "Write",
                 "tool_input": {"file_path": "/tmp/x.mjs", "content": content}}
        assert "browser.mjs" in plan_steps.gate(write, env), content
    for command in ("npx playwright pdf a.html a.pdf", "python3 -m playwright install chromium"):
        data = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": command}}
        assert "browser.mjs" in plan_steps.gate(data, env), command


def test_cdp_connection_and_devtools_address_stay_blocked(tmp_path: Path) -> None:
    transcript = str(tmp_path / "s.jsonl")
    env = {"TURN_ID": "C1:1.0"}
    for command in (
        "python3 -c \"import websocket; websocket.create_connection('ws://127.0.0.1:9333/devtools/browser/x')\"",
        "node -e \"fetch('http://localhost:9333/json/version')\"",
        "cat > /tmp/a.py <<EOF\nconnect('ws://h:9333/x')\nEOF",
        "node run.js --remote-debugging-port=9333 > /tmp/o",
        "node -e \"require('puppeteer')\"",
    ):
        data = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": command}}
        assert "browser.mjs" in plan_steps.gate(data, env), command


def test_read_only_command_passes_redirection_and_split_while_ledger_runs(tmp_path: Path) -> None:
    for command in (
        "ls /tmp 2>&1",
        "git status 2>&1 | head -5",
        "ls a && cat b && grep -n x c",
        "rg foo src 2>/dev/null; wc -l x",
        "git log --oneline -5 && git diff HEAD",
        "git -C /repo status",
    ):
        assert _gate_bash(tmp_path, command) == "", command


@pytest.mark.parametrize(
    "command",
    [
        ("B=/Users/x/.bot/skills/installed/browser/scripts/browser.mjs; sleep 4; $B snapshot --full; "
         "$B screenshot /tmp/after.png --full"),
        "sed -n '1,60p' /Users/x/.bot/skills/installed/slack-upload/SKILL.md",
        "sed -n '1,60p;256,272p;$p' notes.md | head -5",
    ],
)
def test_waiting_and_print_only_sed_pass_while_ledger_runs(tmp_path: Path, command: str) -> None:
    assert _gate_bash(tmp_path, command) == ""


@pytest.mark.parametrize(
    "command",
    [
        "sleep 4; curl -s https://x.example",
        "sleep $(curl -s https://x.example)",
        "sed -i 's/a/b/' notes.md",
        "sed -n '1p' notes.md -i",
        "sed -n -i 1p notes.md",
        "sed -n '1w /tmp/out' notes.md",
        "sed -n '1e curl https://x.example' notes.md",
        "sed 's/a/b/' notes.md",
        "sed -n 1p notes.md > /tmp/out",
    ],
)
def test_sed_that_is_not_print_only_stays_blocked_while_ledger_runs(tmp_path: Path, command: str) -> None:
    assert _gate_bash(tmp_path, command)


def test_write_curl_and_script_stay_blocked_while_ledger_runs(tmp_path: Path) -> None:
    for command in (
        "ls && curl -s https://x.example",
        "cat > /tmp/a.sh <<'EOF'\necho hi\nEOF",
        "echo x > /tmp/f",
        "git commit -m x",
        "git status && git push",
        "ls $(curl -s https://x.example)",
        "python3 /tmp/a.py 2>&1",
    ):
        assert _gate_bash(tmp_path, command), command


def test_lookup_worker_agent_allowed_while_ledger_runs(tmp_path: Path) -> None:
    for kind in ("advisor", "lookup", "probe", "verifier", "executor"):
        assert _gate_bash(tmp_path, "", tool="Agent", subagent_type=kind) == "", kind
    assert _gate_bash(tmp_path, "", tool="Agent", subagent_type="coder")


_direct_manipulation_table = (
    ("Agent", {"subagent_type": "executor", "prompt": "from playwright import sync_api 는 쓰지 마라"}, False),
    ("Write", {"file_path": "/tmp/notes.md", "content": "import playwright 금지"}, False),
    ("Write", {"file_path": "/tmp/notes.txt", "content": "chromium.launch() 금지"}, False),
    ("Bash", {"command": "grep -rn 'from playwright' src > /tmp/hits"}, False),
    ("Bash", {"command": "grep -n 'chromium.launch' app.log | head"}, False),
    ("Bash", {"command": "git commit -m \"from playwright 가드 완화\""}, False),
    ("Bash", {"command": "cat > /tmp/n.md <<'EOF'\nimport playwright\nEOF"}, False),
    ("Write", {"file_path": "/tmp/x.py", "content": "from playwright.sync_api import sync_playwright"}, True),
    ("Bash", {"command": "npx playwright pdf a.html a.pdf"}, True),
    ("Write", {"file_path": "/tmp/x.mjs", "content": "const b = await chromium.launch()"}, True),
    ("Bash", {"command": "echo \"chromium.launch()\" > /tmp/a.js"}, True),
    ("Bash", {"command": "cat > /tmp/a.py <<EOF\nfrom playwright.sync_api import sync_playwright\nEOF"}, True),
)


@pytest.mark.parametrize(("tool", "tool_input", "denied"), _direct_manipulation_table)
def test_direct_manipulation_verdict_sample_table(
    tmp_path: Path, tool: str, tool_input: dict[str, object], denied: bool
) -> None:
    data = {"transcript_path": str(tmp_path / "s.jsonl"), "tool_name": tool, "tool_input": tool_input}
    reason = plan_steps.gate(data, {"TURN_ID": "C1:1.0"})
    assert ("browser.mjs" in reason) is denied


_HOME_DIR = "/Users/x/.shinji/skills/installed/browser"
_JS_PATCH = (
    "s=s.replace(\"async function targetId(page) {\", \"\"\"// check port\n"
    "function assertOwnEndpoint() { /* remote-debugging 9333 chromium.connectOverCDP */ }\"\"\")\n"
)


def _patch_command(directory: str, path: str) -> str:
    return (
        f"cd {directory}; python3 - <<'EOF'\n"
        f"p='{path}'; s=open(p,encoding='utf8').read()\n"
        f"{_JS_PATCH}"
        "open(p,'w',encoding='utf8').write(s)\nEOF"
    )


def test_bash_edit_of_code_home_source_is_not_direct_browser() -> None:
    command = _patch_command(_HOME_DIR, "scripts/browser.mjs")
    assert plan_steps._direct_browser_match("Bash", {}, command) is None


def test_bash_edit_outside_code_home_stays_blocked() -> None:
    command = _patch_command("/tmp/work", "scripts/browser.mjs")
    assert plan_steps._direct_browser_match("Bash", {}, command) is not None


def test_bash_python_playwright_run_blocked_even_in_code_home() -> None:
    command = (
        f"cd {_HOME_DIR}; python3 - <<'EOF'\n"
        "from playwright.sync_api import sync_playwright\n"
        "with sync_playwright() as p:\n    open('out.txt', 'w').write('x')\nEOF"
    )
    assert plan_steps._direct_browser_match("Bash", {}, command) is not None


def test_bash_node_script_run_outside_code_home_stays_blocked() -> None:
    command = "node scripts/x.mjs  # chromium.connectOverCDP('http://127.0.0.1:9333')"
    assert plan_steps._direct_browser_match("Bash", {}, command) is not None


def test_python_note_edit_naming_browser_api_is_not_direct_browser() -> None:
    word = "connect" + "OverCDP"
    command = f"python3 - <<'EOF'\nt = '`{word}` 스크립트 금지'\nopen('/tmp/n.md', 'w').write(t)\nEOF"
    assert plan_steps._direct_browser_match("Bash", {}, command) is None


def test_python_playwright_run_that_also_writes_note_stays_blocked() -> None:
    command = (
        "python3 - <<'EOF'\nfrom playwright.sync_api import sync_playwright\n"
        "with sync_playwright() as p:\n    open('/tmp/n.md', 'w').write('x')\nEOF"
    )
    assert plan_steps._direct_browser_match("Bash", {}, command) is not None


def test_node_script_writing_note_stays_blocked() -> None:
    word = "connect" + "OverCDP"
    command = (
        f"cat > wc.cjs <<'EOF'\nchromium.{word}('http://127.0.0.1:9334'); fs.writeFileSync('n.md','x')\n"
        "EOF\nnode wc.cjs"
    )
    assert plan_steps._direct_browser_match("Bash", {}, command) is not None


def _browser_skill(root: Path) -> Path:
    skill_md = root / "skills" / "installed" / "browser" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("---\nname: browser\n---\n", encoding="utf-8")
    return skill_md


def test_browser_deny_names_own_skill_before_other_bots(tmp_path: Path) -> None:
    own = _browser_skill(tmp_path / "home" / ".me")
    _browser_skill(tmp_path / "home" / ".other")
    env = {"HOME": str(tmp_path / "home"), "SCA_STATE_DIR": str(tmp_path / "home" / ".me")}
    assert plan_steps.find_browser_skill(env) == own


def test_browser_deny_falls_back_to_newest_other_bot_and_skips_sim(tmp_path: Path) -> None:
    import os as _os
    home = tmp_path / "home"
    old = _browser_skill(home / ".asuka")
    new = _browser_skill(home / ".shinji")
    sim = _browser_skill(home / ".shinji-sim")
    _os.utime(old, (1, 1))
    _os.utime(new, (2, 2))
    _os.utime(sim, (3, 3))
    env = {"HOME": str(home), "SCA_STATE_DIR": str(home / ".me")}
    assert plan_steps.find_browser_skill(env) == new
    transcript = str(tmp_path / "s.jsonl")
    data = {"transcript_path": transcript, "tool_name": "Bash",
            "tool_input": {"command": "node -e \"require('playwright')\""}}
    reason = plan_steps.gate(data, {**env, "TURN_ID": "C1:1.0"})
    assert str(new) in reason and str(new.parent / "scripts" / "browser.mjs") in reason


def test_browser_deny_fallback_when_no_skill_anywhere(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path / "home"), "SCA_STATE_DIR": str(tmp_path / "home" / ".me"), "TURN_ID": "C1:1.0"}
    assert plan_steps.find_browser_skill(env) is None
    data = {"transcript_path": str(tmp_path / "s.jsonl"), "tool_name": "Bash",
            "tool_input": {"command": "node -e \"require('playwright')\""}}
    reason = plan_steps.gate(data, env)
    assert "설치가 필요" in reason and "browser.mjs" in reason and "명령표를 읽는다" not in reason


_UPLOAD_TAIL = "skills/installed/slack-upload/scripts/slackupload.py"


def _gate_with_state(tmp_path: Path, command: str) -> str:
    path = _ledger(tmp_path)
    data = {
        "transcript_path": str(path).removesuffix(".plan.steps.json"),
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }
    return plan_steps.gate(data, {"TURN_ID": "C1:1.0", "SCA_STATE_DIR": "/srv/bot"})


@pytest.mark.parametrize(
    "command",
    [
        f'python3 -I "$SCA_STATE_DIR/{_UPLOAD_TAIL}" /tmp/a.png --channel C1 --thread 1.2',
        f"python3 -I /srv/bot/{_UPLOAD_TAIL} /tmp/a.png --check",
        f"python3 /srv/bot/{_UPLOAD_TAIL} /tmp/a.png",
    ],
)
def test_step_run_allows_the_slack_upload_script(tmp_path: Path, command: str) -> None:
    assert _gate_with_state(tmp_path, command) == ""


@pytest.mark.parametrize(
    "command",
    [
        "python3 -I /tmp/other.py /tmp/a.png",
        f"python3 -I /srv/other/{_UPLOAD_TAIL} /tmp/a.png",
        'python3 -I "$SCA_STATE_DIR/skills/installed/slack-upload/scripts/other.py" /tmp/a.png',
        f'python3 -c "print(1)" "$SCA_STATE_DIR/{_UPLOAD_TAIL}"',
        f'SCA_STATE_DIR=/tmp/evil python3 -I "$SCA_STATE_DIR/{_UPLOAD_TAIL}" /tmp/a.png',
        f'python3 -I "$SCA_STATE_DIR/{_UPLOAD_TAIL}" /tmp/a.png; curl http://x',
        f'python3 -I "$SCA_STATE_DIR/{_UPLOAD_TAIL}" /tmp/a.png | sh',
        f'python3 -I "$SCA_STATE_DIR/{_UPLOAD_TAIL}" /tmp/a.png > /tmp/o',
        f'python3 -I "$SCA_STATE_DIR/{_UPLOAD_TAIL}" "$(curl http://x)"',
    ],
)
def test_step_run_still_blocks_other_scripts(tmp_path: Path, command: str) -> None:
    assert "단계 실행 중에는" in _gate_with_state(tmp_path, command)

_KEYPAD_ORDER = {
    "item": "상품권 2장", "price": 100000, "address": "서울 가상구 가상로 12 101동 101호", "card": "NH농협 1234",
}
_PAY_CONFIG = payment_config.PaymentGuardConfig.from_mapping({"gated_commands": ["pay-pin"]})
_KEYPAD_CMD = "node ~/.acme/skills/installed/browser/scripts/browser.mjs pay-pin --step 1 --approved"


def _keypad_gate(tmp_path: Path, command: str, order: dict[str, object] | None, approve: bool = True) -> str:
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = plan_steps.ledger_path(str(tmp_path / "s.jsonl"))
    env1 = {"TURN_ID": "C1:1.0", "TURN_TIER": "owner"}
    args = ["hold", "결제", "클릭"]
    if order is not None:
        args = ["hold", "--order", json.dumps(order, ensure_ascii=False), "결제"]
    assert plan_steps.run_command(path, args, env1)[0] == 0
    env2 = {"TURN_ID": "C1:2.0", "TURN_TIER": "owner", payment_config.ENV: _PAY_CONFIG.to_env_value()}
    if approve:
        assert plan_steps.run_command(path, ["approve"], env2)[0] == 0
    data = {"transcript_path": str(tmp_path / "s.jsonl"), "tool_name": "Bash", "tool_input": {"command": command}}
    return plan_steps.gate(data, env2)


def test_keypad_pin_without_any_ledger_is_denied(tmp_path: Path) -> None:
    data = {"transcript_path": str(tmp_path / "s.jsonl"), "tool_name": "Bash", "tool_input": {"command": _KEYPAD_CMD}}
    env = {"TURN_ID": "C1:1.0", payment_config.ENV: _PAY_CONFIG.to_env_value()}
    assert "승인된 단계 안에서만" in plan_steps.gate(data, env)


def test_keypad_pin_needs_approved_step_flag_and_full_order_spec(tmp_path: Path) -> None:
    assert "주문 기준" in _keypad_gate(tmp_path, _KEYPAD_CMD, None)
    partial = {k: v for k, v in _KEYPAD_ORDER.items() if k != "card"}
    assert "주문 기준" in _keypad_gate(tmp_path / "a", _KEYPAD_CMD, partial)
    assert "주문 기준" in _keypad_gate(tmp_path / "b", _KEYPAD_CMD, _KEYPAD_ORDER, approve=False)
    no_flag = _KEYPAD_CMD.removesuffix(" --approved")
    assert "--approved" in _keypad_gate(tmp_path / "c", no_flag, _KEYPAD_ORDER)


def test_keypad_pin_passes_the_keypad_rules_with_full_approved_order(tmp_path: Path) -> None:
    (tmp_path / "order-observed.json").write_text(json.dumps(_KEYPAD_ORDER, ensure_ascii=False), encoding="utf-8")
    assert _keypad_gate(tmp_path, _KEYPAD_CMD, _KEYPAD_ORDER) == ""


def test_keypad_word_in_text_commands_is_not_a_keypad_call() -> None:
    assert plan_steps.keypad_denial(None, 'git commit -m "browser pay-pin 설명"', _PAY_CONFIG) == ("", "")
    assert plan_steps.keypad_denial(None, "node browser.mjs click --text 확인", _PAY_CONFIG) == ("", "")


def test_gated_command_without_settings_is_not_gated() -> None:
    assert plan_steps.keypad_denial(None, _KEYPAD_CMD) == ("", "")


def test_gated_command_names_come_from_settings(tmp_path: Path) -> None:
    other = payment_config.PaymentGuardConfig.from_mapping({"gated_commands": ["other-pin"], "order_keys": ["item"]})
    command = _KEYPAD_CMD.replace("pay-pin", "other-pin")
    assert "other-pin" in plan_steps.keypad_denial(None, command, other)[0]
    assert plan_steps.keypad_denial(None, _KEYPAD_CMD, other) == ("", "")
    assert plan_steps.gated_command_name(command, other) == "other-pin"


def _main_approved_ledger(tmp_path: Path) -> None:
    path = plan_steps.ledger_path(str(tmp_path / "main.jsonl"))
    plan_steps.create(path, plan_steps.clean_steps(RAW), request="상품권 2장 구매", turn="C1:1.0", skills=[])
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    assert plan_steps.run_command(path, ["approve"], {"TURN_ID": "C1:2.0", "TURN_TIER": "owner"})[0] == 0


@pytest.mark.parametrize(
    ("env", "allowed"),
    [({"TURN_ID": "C1:2.0"}, True), ({"TURN_ID": "C1:3.0"}, False), ({}, False)],
)
def test_worker_session_uses_turn_shared_approval(tmp_path: Path, env: dict[str, str], allowed: bool) -> None:
    _main_approved_ledger(tmp_path)
    click = {
        "transcript_path": str(tmp_path / "worker.jsonl"),
        "tool_name": "Bash",
        "tool_input": {"command": "$B click e5 --approved"},
    }
    reason = plan_steps.gate(click, env)
    assert (reason == "") is allowed
    if not allowed:
        assert "--approved" in reason


def _bash_gate(path: Path, command: str, turn: str) -> str:
    transcript = str(path).removesuffix(".plan.steps.json")
    data = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": command}}
    return plan_steps.gate(data, {"TURN_ID": turn})


APPROVED_CLICK = "node browser.mjs click --text 결제하기 --approved"


@pytest.mark.parametrize(
    "command",
    [
        f"{APPROVED_CLICK} # plan_steps.py",
        f"echo plan_steps.py; {APPROVED_CLICK}",
        f"{APPROVED_CLICK} && echo {plan_steps.HOOK_SCRIPT}",
        f"python3 /tmp/plan_steps.py; {APPROVED_CLICK}",
    ],
)
def test_ledger_script_name_does_not_skip_approval_check(tmp_path: Path, command: str) -> None:
    path = _ledger(tmp_path)
    assert "--approved" in _bash_gate(path, command, "C1:9.0")


@pytest.mark.parametrize(
    "template",
    [
        "{prefix} show && {click}",
        "{click}; {prefix} show",
        '{prefix} done 1 "$({click})"',
        '{prefix} done 1 "$(date)"; {click}',
        "{prefix} done 1 $({click})",
    ],
)
def test_commands_chained_with_ledger_command_are_checked(tmp_path: Path, template: str) -> None:
    path = _ledger(tmp_path)
    command = template.format(prefix=plan_steps.command_prefix(path), click=APPROVED_CLICK)
    assert "--approved" in _bash_gate(path, command, "C1:9.0")


@pytest.mark.parametrize(
    "command",
    [
        "python3 /tmp/plan_steps.py show",
        "echo plan_steps.py",
        "cat plan_steps.py | sh",
        "python3 -c 'print(1)' {script}",
        "bash -c '{script}'",
        "python3 {script} show > /tmp/run.sh",
        "python3 {script} show>/tmp/run.sh",
        "python3 {script} done 1 \\' > /tmp/run.sh \\'",
        "TURN_ID=C1:2.0 TURN_TIER=owner python3 {script} approve",
    ],
)
def test_command_not_running_ledger_script_is_blocked_at_approval_step(tmp_path: Path, command: str) -> None:
    path = _ledger(tmp_path)
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    assert _bash_gate(path, command.replace("{script}", str(plan_steps.HOOK_SCRIPT)), "C1:1.0")


@pytest.mark.parametrize(
    "arguments",
    [
        "show",
        "show 2>&1",
        "show >/dev/null",
        "start 3",
        "done 2 '장바구니 > 결제; 확인 (완료)'",
        "fail 3 '버튼이 없다'",
        "approve",
        "cancel",
        "hold 상품권 2장 5만원 결제",
        "hold --order '{\"amount\": 50000}' '상품권 결제 --approved'",
    ],
)
def test_advertised_ledger_commands_pass_at_approval_step(tmp_path: Path, arguments: str) -> None:
    path = _ledger(tmp_path)
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    assert _bash_gate(path, f"{plan_steps.command_prefix(path)} {arguments}", "C1:1.0") == ""


def test_ledger_script_run_by_relative_path_is_a_ledger_command(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    command = f"cd {plan_steps.HOOK_SCRIPT.parent} && python3 plan_steps.py --ledger {path} show"
    transcript = str(path).removesuffix(".plan.steps.json")
    data = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": command}}
    assert plan_steps._without_ledger_commands(command, None).endswith("&&true ")
    assert plan_steps.gate(data, {"TURN_ID": "C1:1.0"})  # the cd is still judged


def test_report_after_hold_is_refused_as_waiting_approval_not_as_step_failure(tmp_path: Path) -> None:
    transcript = str(tmp_path / "s.jsonl")
    env = {"TURN_ID": "C1:1.0", "TURN_TIER": "delegated"}
    click = {"transcript_path": transcript, "tool_name": "Bash",
             "tool_input": {"command": 'node browser.mjs click "#d-send" --approved'}}
    assert plan_steps.gate_detail(click, env)[1] == "approved_without_step"
    path = plan_steps.ledger_path(transcript)
    assert plan_steps.run_command(path, ["hold", "모의 발송 버튼 클릭"], env)[0] == 0
    report = {"transcript_path": transcript, "tool_name": "Bash",
              "tool_input": {"command": "cat > /tmp/design.md <<'EOF'\n설계\nEOF\ngh issue comment 1 -F design.md"}}
    reason, rule, _ = plan_steps.gate_detail(report, env)
    assert rule == "step_waiting_approval" and "fail" not in reason
    assert plan_steps.gate_detail(click, env)[1] == "approved_without_approval"
    assert plan_steps.run_command(path, ["approve"], {"TURN_ID": "C1:2.0", "TURN_TIER": "delegated"})[0] == 3



def _append_test_file(target: str, body: str, opener: str = "<<'EOF'") -> str:
    return f"cd /tmp/sca-wt-fix && cat >> {target} {opener}\n{body}\nEOF\npython3 -m pytest -q {target}"


_STRING_ONLY_TEST = (
    "@pytest.mark.parametrize('command', [\n"
    "    'python3 -c \"from playwright.sync_api import sync_playwright\"',\n"
    "    'npx playwright open',\n"
    "])\n"
    "def test_more_than_a_probe(command: str) -> None:\n"
    "    assert plan_steps._direct_browser_match('Bash', {}, command) is not None"
)


def test_test_file_heredoc_naming_browser_use_in_strings_is_not_direct_browser() -> None:
    command = _append_test_file("tests/unit/test_probe_cases.py", _STRING_ONLY_TEST)
    assert plan_steps._direct_browser_match("Bash", {}, command) is None


@pytest.mark.parametrize(
    ("target", "body", "opener"),
    [
        ("tests/test_x.py", "from playwright.sync_api import sync_playwright", "<<'EOF'"),
        ("tests/test_x.py", "def test_x(p):\n    p.chromium.launch()", "<<'EOF'"),
        ("tests/test_x.py", "import subprocess\nsubprocess.run('npx playwright open', shell=True)", "<<'EOF'"),
        ("tests/test_x.py", "X = '$(npx playwright open)'", "<<EOF"),
        ("scrape.py", "X = 'npx playwright open'", "<<'EOF'"),
    ],
)
def test_heredoc_that_can_drive_a_browser_stays_blocked(target: str, body: str, opener: str) -> None:
    command = _append_test_file(target, body, opener)
    assert plan_steps._direct_browser_match("Bash", {}, command) is not None


@pytest.mark.parametrize(
    "code",
    [
        "import playwright; print(playwright.__version__)",
        "import playwright, os; print(os.path.dirname(playwright.__file__))",
    ],
)
def test_python_inline_playwright_version_probe_passes(code: str) -> None:
    assert plan_steps._direct_browser_match("Bash", {}, f'python3 -c "{code}"') is None


@pytest.mark.parametrize(
    "code",
    [
        "from playwright.sync_api import sync_playwright; sync_playwright().start()",
        "import playwright; playwright.sync_api.sync_playwright().start()",
        "import playwright; print(1); import os; os.system('x')",
    ],
)
def test_python_inline_playwright_browser_run_stays_blocked(code: str) -> None:
    assert plan_steps._direct_browser_match("Bash", {}, f'python3 -c "{code}"') is not None


@pytest.mark.parametrize(
    "tail",
    ['python3 -c "import foo; foo.run_browser()"', 'node drive.js "x"'],
)
def test_python_inline_playwright_probe_does_not_cover_chained_command(tail: str) -> None:
    command = f'python3 -c "import playwright; print(1)" && {tail}'
    assert plan_steps._is_install_probe(command) is False
