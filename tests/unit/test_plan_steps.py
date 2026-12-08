"""guard/plan_steps: step ledger, approval gate, replan cap, step injection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from slack_cli_agent.guard import plan_start, plan_steps
from slack_cli_agent.guard.pretool import plan_gate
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


def test_순서를_건너뛴_start_는_거부된다(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    code, out = plan_steps.run_command(path, ["start", "2"])
    assert code == 3 and "1단계가 끝나지 않았다" in out


def test_승인_단계는_승인_없이_시작되지_않는다(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    code, out = plan_steps.run_command(path, ["start", "3"])
    assert code == 3 and "승인" in out


def test_계획한_턴과_비소유자_턴은_승인할_수_없다(tmp_path: Path) -> None:
    path = _ledger(tmp_path, turn="C1:1.0")
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    same = plan_steps.run_command(path, ["approve"], {"TURN_ID": "C1:1.0", "TURN_TIER": "owner"})
    other = plan_steps.run_command(path, ["approve"], {"TURN_ID": "C1:2.0", "TURN_TIER": "member"})
    ok = plan_steps.run_command(path, ["approve"], {"TURN_ID": "C1:2.0", "TURN_TIER": "owner"})
    assert same[0] == 3 and other[0] == 3 and ok[0] == 0
    assert plan_steps.run_command(path, ["start", "3"])[0] == 0


def test_게이트는_계획한_턴에서_승인_단계_앞의_쓰기_도구를_막는다(tmp_path: Path) -> None:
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


def test_승인_기록_없이는_approved_플래그를_막는다(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    transcript = str(path).removesuffix(".plan.steps.json")
    data = {"transcript_path": transcript, "tool_name": "Bash",
            "tool_input": {"command": "node browser.mjs click --text 결제하기 --approved"}}
    assert "--approved" in plan_steps.gate(data, {"TURN_ID": "C1:9.0"})


def test_실패하면_재계획하고_상한에서_멈춘다(tmp_path: Path) -> None:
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


def test_스킬_목록을_frontmatter_에서_읽는다(tmp_path: Path) -> None:
    skill = tmp_path / "browser"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: browser\ndescription: 브라우저 조작\n---\n본문\n", encoding="utf-8")
    assert [(s["name"], s["description"]) for s in plan_steps.scan_skills(tmp_path)] == [("browser", "브라우저 조작")]


def test_설명_끝의_트리거_낱말이_잘리지_않는다(tmp_path: Path) -> None:
    skill = tmp_path / "casting"
    skill.mkdir()
    desc = "쓰임" * 200 + ' 트리거 - "팀으로 해줘".'
    (skill / "SKILL.md").write_text(f"---\nname: casting\ndescription: {desc}\n---\n본문\n", encoding="utf-8")
    assert "팀으로 해줘" in plan_steps.scan_skills(tmp_path)[0]["description"]


def test_계획_파일의_steps_가_장부가_되고_주입된다(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transcript = str(tmp_path / "s.jsonl")
    monkeypatch.setenv("SCA_PLAN_STEPS", "1")
    monkeypatch.setenv("PLAN_GATE", "3")
    monkeypatch.setenv("TURN_ID", "C1:1.0")
    monkeypatch.setenv("SCA_PLAN_SKILLS", json.dumps([{"name": "browser", "description": "브라우저"}]))
    plan_start.prompt_path(transcript).write_text("상품권 2장 구매", encoding="utf-8")

    class Proc:
        stdout = json.dumps({"type": "result", "structured_output": {"type": "short", "branches": [], "steps": RAW}})

    record = plan_start.run(transcript, caller=lambda *a: Proc())
    assert record["status"] == "ok" and record["steps_ledger"] == "created:3"
    verdict, context = plan_gate.decide({"transcript_path": transcript})
    assert verdict == "inject"
    assert plan_gate.STEPS_HEAD in context and "[승인 필요]" in context
    assert "start N" in context and "--ledger" in context


def test_진행_표시는_실행_중_단계를_보여_준다(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    plan_steps.run_command(path, ["start", "1"])
    log = tmp_path / "progress.log"
    transcript = str(path).removesuffix(".plan.steps.json")
    progress_hook.record(log, json.dumps({"tool_name": "Bash", "transcript_path": transcript}))
    assert ProgressLogReader().read_new_labels(log) == ["1/3 상품 페이지 열기"]


def test_스킬_단계가_없는_계획은_장부를_만들지_않는다(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transcript = str(tmp_path / "s.jsonl")
    monkeypatch.setenv("SCA_PLAN_SKILLS", json.dumps([{"name": "browser", "description": "브라우저"}]))
    monkeypatch.setenv("TURN_ID", "C1:1.0")
    raw = [
        {"do": "pytest 실행", "tool": "Bash", "approval": False},
        {"do": "결과 보고", "tool": "확인 필요", "approval": False},
    ]
    assert plan_start._write_ledger(transcript, raw, "시험 돌려 줘") == "none:no_skill"
    assert not plan_steps.ledger_path(transcript).exists()
    assert plan_start._write_ledger(transcript, RAW, "상품권 2장 구매") == "created:3"


def test_승인_대기_장부는_스킬_없는_새_계획에도_남는다(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _ledger(tmp_path)
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    transcript = str(path).removesuffix(".plan.steps.json")
    monkeypatch.setenv("SCA_PLAN_SKILLS", json.dumps([{"name": "browser", "description": "브라우저"}]))
    raw = [{"do": "승인 기록", "tool": "Bash", "approval": False}]
    assert plan_start._write_ledger(transcript, raw, "승인") == "kept_waiting"
    assert path.exists()


def test_executor_는_승인_단계_앞까지_한_번에_넘긴다() -> None:
    assert "한 번에 모두 넘긴다" in plan_gate.STEPS_EXECUTOR
    assert "한 번에 모두 넘긴다" in plan_gate.STEPS_EXECUTOR_RESUME


def test_승인_턴에서_approve_전_executor_호출은_막는다(tmp_path: Path) -> None:
    path = _ledger(tmp_path, turn="C1:1.0")
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    transcript = str(path).removesuffix(".plan.steps.json")
    call = {"transcript_path": transcript, "tool_name": "Agent", "tool_input": {"subagent_type": "executor"}}
    later = {"TURN_ID": "C1:2.0", "TURN_TIER": "owner"}
    assert "approve" in plan_steps.gate(call, later)
    lookup = {**call, "tool_input": {"subagent_type": "lookup"}}
    assert plan_steps.gate(lookup, later) == ""
    assert plan_steps.run_command(path, ["approve"], later)[0] == 0
    assert plan_steps.gate(call, later) == ""


def test_승인_대기_단계는_첫_응답_전에_알린다(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _ledger(tmp_path, turn="C1:1.0")
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    transcript = str(path).removesuffix(".plan.steps.json")
    monkeypatch.setenv("SCA_PLAN_STEPS", "1")
    monkeypatch.setenv("TURN_TIER", "owner")
    monkeypatch.setenv("TURN_ID", "C1:2.0")
    text = plan_start._waiting_context({"transcript_path": transcript})
    assert "3. 결제하기 클릭" in text and "approve" in text
    monkeypatch.setenv("TURN_ID", "C1:1.0")
    assert plan_start._waiting_context({"transcript_path": transcript}) == ""
    monkeypatch.setenv("TURN_ID", "C1:2.0")
    monkeypatch.setenv("TURN_TIER", "member")
    assert plan_start._waiting_context({"transcript_path": transcript}) == ""


def test_start_없는_done_은_거부된다(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    code, out = plan_steps.run_command(path, ["done", "1"])
    assert code == 3 and "start 1" in out


def test_승인_단계는_done_으로_건너뛸_수_없다(tmp_path: Path) -> None:
    path = _ledger(tmp_path)
    for n in ("1", "2"):
        plan_steps.run_command(path, ["start", n])
        plan_steps.run_command(path, ["done", n])
    assert plan_steps.run_command(path, ["done", "3"])[0] == 3
    ledger = plan_steps.read(path)
    assert ledger is not None and ledger["status"] == "active"


def test_장부가_있으면_브라우저를_직접_다루는_코드를_막는다(tmp_path: Path) -> None:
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


def test_장부가_없어도_approved_는_막고_hold_로_승인을_받는다(tmp_path: Path) -> None:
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


def test_도구_이름에_스킬이_섞여_있어도_장부를_만든다(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transcript = str(tmp_path / "s.jsonl")
    monkeypatch.setenv("SCA_PLAN_SKILLS", json.dumps([{"name": "browser", "description": "브라우저"}]))
    raw = [{"do": "로그인", "tool": "vault, browser", "approval": False}]
    assert plan_start._write_ledger(transcript, raw, "로그인") == "created:1"


def test_장부가_멈춰도_직접_조작과_approved_는_막는다(tmp_path: Path) -> None:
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


def test_장부가_없어도_직접_조작은_막고_조회와_코드_수정은_둔다(tmp_path: Path) -> None:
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


def test_장부가_도는_동안_허용_목록_밖의_명령은_막는다(tmp_path: Path) -> None:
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


def test_승인_대기_중_다른_요청_턴은_허용_목록을_걸지_않는다(tmp_path: Path) -> None:
    path = _ledger(tmp_path, turn="C1:1.0")
    transcript = str(path).removesuffix(".plan.steps.json")
    data = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": "curl -s https://x.example"}}
    assert plan_steps.gate(data, {"TURN_ID": "C1:1.0"})
    assert plan_steps.gate(data, {"TURN_ID": "C1:2.0"}) == ""


def test_저장과_실행을_나눈_직접_스크립트도_막는다(tmp_path: Path) -> None:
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


def test_커밋_메시지_속_approved_낱말은_승인_클릭이_아니다() -> None:
    assert not plan_steps._approved_click('git commit -m "browser: --approved 플래그 설명"')
    assert not plan_steps._approved_click("git commit -m 'fix browser approve gate'")
    assert not plan_steps._approved_click("cat > /tmp/n <<'EOF'\n$B click --approved\nEOF")


def test_실제_approved_클릭은_계속_승인_클릭이다() -> None:
    assert plan_steps._approved_click("$B click e5 --approved")
    assert plan_steps._approved_click("git status; $B click e5 --approved")
    assert plan_steps._approved_click("bash -c '$B click e5 --approved'")


def test_포트와_경로에_든_9333_은_직접_조작이_아니다(tmp_path: Path) -> None:
    transcript = str(tmp_path / "s.jsonl")
    env = {"TURN_ID": "C1:1.0"}
    for command in (
        "ls /tmp/19333 > /tmp/o",
        "python3 - <<'EOF' > /tmp/o\nimport json\nopen('/x/sessions/9333-ab.jsonl').read()\nEOF",
    ):
        data = {"transcript_path": transcript, "tool_name": "Bash", "tool_input": {"command": command}}
        assert plan_steps.gate(data, env) == ""


def test_stderr_합치기는_파일_쓰기가_아니라_조회는_통과한다(tmp_path: Path) -> None:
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


def test_라이브러리_이름만_든_메모와_집계_스크립트는_통과한다(tmp_path: Path) -> None:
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


def test_코드로_쓴_라이브러리는_계속_막는다(tmp_path: Path) -> None:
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


def test_CDP_접속과_devtools_주소는_계속_막는다(tmp_path: Path) -> None:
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


def test_장부가_도는_동안_읽기_전용_명령은_리디렉션과_분할에도_통과한다(tmp_path: Path) -> None:
    for command in (
        "ls /tmp 2>&1",
        "git status 2>&1 | head -5",
        "ls a && cat b && grep -n x c",
        "rg foo src 2>/dev/null; wc -l x",
        "git log --oneline -5 && git diff HEAD",
        "git -C /repo status",
    ):
        assert _gate_bash(tmp_path, command) == "", command


def test_장부가_도는_동안_쓰기와_curl_과_스크립트는_계속_막는다(tmp_path: Path) -> None:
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


def test_장부가_도는_동안_조회_작업자_Agent_는_허용한다(tmp_path: Path) -> None:
    for kind in ("advisor", "lookup", "probe", "verifier", "executor"):
        assert _gate_bash(tmp_path, "", tool="Agent", subagent_type=kind) == "", kind
    assert _gate_bash(tmp_path, "", tool="Agent", subagent_type="coder")


_직접_조작_표 = (
    # (도구, 입력, 거부 여부)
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


@pytest.mark.parametrize(("tool", "tool_input", "denied"), _직접_조작_표)
def test_직접_조작_판정_사례표(tmp_path: Path, tool: str, tool_input: dict[str, object], denied: bool) -> None:
    data = {"transcript_path": str(tmp_path / "s.jsonl"), "tool_name": tool, "tool_input": tool_input}
    reason = plan_steps.gate(data, {"TURN_ID": "C1:1.0"})
    assert ("browser.mjs" in reason) is denied
