"""Step ledger: small ordered steps, their state, and the approval gate.

``hold`` writes a one-step ledger for a payment, order or delivery as
``<transcript>.plan.steps.json``. The main session (or the executor subagent
it hands the steps to) marks each step as it goes:

    <python> plan_steps.py --ledger <path> hold [--order JSON] what
    <python> plan_steps.py --ledger <path> show
    <python> plan_steps.py --ledger <path> start N
    <python> plan_steps.py --ledger <path> done N [note]
    <python> plan_steps.py --ledger <path> fail N reason
    <python> plan_steps.py --ledger <path> approve
    <python> plan_steps.py --ledger <path> cancel

``fail`` replans the remaining steps with one tool-less model call, up to
MAX_REPLANS times; past that the ledger halts and the step must be reported.

Approval is enforced in code, not asked of the model:

- ``start`` refuses an approval step that is not approved
- ``approve`` is refused in the turn that wrote the ledger and on any tier
  other than owner, so the turn that reaches an approval step always ends
  and asks first
- the PreToolUse gate (``--gate``) denies non-read tools in that turn once
  the next step needs approval, and denies the browser skill's
  ``--approved`` flag on every turn until a step is approved

Runs as a script by path. The gate never fails the
tool call: every error path ends in exit 0 with nothing printed.
"""

from __future__ import annotations

import ast
import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

try:
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.claude_call import ONE_SHOT_JUDGE_ENV, result_event, run_claude
except ImportError:  # pragma: no cover - run straight from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from slack_cli_agent.guard import hookkit
    from slack_cli_agent.guard.claude_call import ONE_SHOT_JUDGE_ENV, result_event, run_claude

from slack_cli_agent.guard import order_match, payment_config
from slack_cli_agent.storage.atomic_file import write_text_atomic

HOOK_SCRIPT = Path(__file__).resolve()
#: The approval gate's name in guard replies and the guard log.
NAME = "plan_steps"

#: Model override of the replan call.
REPLAN_MODEL_ENV = "SCA_PLAN_MODEL"
DEFAULT_REPLAN_MODEL = "haiku"
STEPS_MAX = 12
MAX_REPLANS = 2
#: A ledger waiting for approval may wait for hours; past a day it is dropped.
STALE_SEC = 24 * 3600.0
REPLAN_TIMEOUT_SEC = 30.0
OWNER_TIERS = frozenset({"owner", "owner_trusted"})
READ_TOOLS = frozenset({"Read", "Grep", "Glob", "WebSearch", "WebFetch", "TodoWrite", "ToolSearch"})
APPROVED_FLAG = "--approved"
ORDER_FLAG = "--order"
#: A library name alone is prose (a memo, a grep pattern, a keyword list);
#: only its use as code counts: an import, a require, a CLI call, or an API call.
DIRECT_BROWSER_USE = re.compile(
    r"""(?:^|[^\w.])(?:import|from)\s+(?:playwright|pyppeteer)\b"""
    r"""|(?:from|require\(|import\()\s*['"](?:playwright|puppeteer)"""
    r"""|\b(?:npx|bunx|pnpm\s+dlx)\s+(?:playwright|puppeteer)\b"""
    r"""|\bpython3?\s+-m\s+playwright\b"""
    r"""|\bplaywright\s+(?:install|open|codegen|screenshot|pdf)\b"""
    r"""|connectovercdp|chromium\.(?:connect|launch)|puppeteer\.(?:connect|launch)""",
    re.MULTILINE,
)
#: Prose files hold notes about tools, not runnable code.
PROSE_SUFFIXES = (".md", ".markdown", ".txt", ".rst")
#: The debug port and devtools endpoint only count as a call target: a host
#: or port option, a ws URL, or the DevTools endpoint names. A path or id that
#: merely contains the digits does not.
CDP_CONTEXT = re.compile(
    r":9333(?!\d)|port\W{0,4}9333(?!\d)|wss?://\S*(?:9333|devtools)"
    r"|devtools/(?:browser|page)|devtoolsactiveport|remote-debugging|cdpsession|chrome-remote-interface"
)

PENDING, RUNNING, DONE, FAILED, SKIPPED = "pending", "running", "done", "failed", "skipped"
FINISHED = frozenset({DONE, SKIPPED})


def ledger_path(transcript_path: str) -> Path:
    return Path(transcript_path + ".plan.steps.json")


def _write(path: Path, ledger: dict[str, Any]) -> None:
    ledger["updated_at"] = time.time()
    write_text_atomic(path, json.dumps(ledger, ensure_ascii=False, indent=1), mode=0o666, parents=False)


def read(path: Path, now: float | None = None) -> dict[str, Any] | None:
    try:
        ledger = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(ledger, dict) or not isinstance(ledger.get("steps"), list):
        return None
    stamp = ledger.get("updated_at") or ledger.get("created_at") or 0
    if not isinstance(stamp, (int, float)) or (now or time.time()) - stamp > STALE_SEC:
        return None
    return ledger


def clean_steps(raw: Any) -> list[dict[str, Any]]:
    """Raw step entries as ledger steps; malformed entries are dropped."""
    steps = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("do"), str) or not item["do"].strip():
            continue
        tool = str(item.get("tool") or "")
        steps.append({
            "do": " ".join(item["do"].split()), "tool": tool.strip() or "확인 필요",
            "approval": bool(item.get("approval")), "status": PENDING, "note": "",
        })
    for i, step in enumerate(steps[:STEPS_MAX], start=1):
        step["n"] = i
    return steps[:STEPS_MAX]


def create(
    path: Path, steps: list[dict[str, Any]], *, request: str, turn: str, skills: list[dict[str, str]],
) -> dict[str, Any]:
    now = time.time()
    ledger = {
        "created_at": now, "turn": turn, "request": request[-4000:], "steps": steps,
        "replans": 0, "status": "active", "approved_turn": "",
        "skills": [{"name": s["name"], "description": s.get("description", "")} for s in skills],
    }
    _write(path, ledger)
    return ledger


def next_step(ledger: dict[str, Any]) -> dict[str, Any] | None:
    for step in ledger.get("steps") or []:
        if isinstance(step, dict) and step.get("status") not in FINISHED:
            return step
    return None


def waiting_approval(ledger: dict[str, Any]) -> dict[str, Any] | None:
    """The next step when it needs approval and has none; else None."""
    if ledger.get("status") != "active":
        return None
    step = next_step(ledger)
    if step and step.get("approval") and not step.get("approved"):
        return step
    return None


def order_mismatch(path: Path, ledger: dict[str, Any], aliases_path: Path | None = None) -> str:
    """Why the observed order differs from an approved step's order spec; "" when it
    matches or no approved step carries a spec (old behavior)."""
    specs = [
        s["order"] for s in ledger.get("steps") or []
        if isinstance(s, dict) and s.get("approved") and s.get("status") not in FINISHED and s.get("order")
    ]
    if not specs:
        return ""
    try:
        observed = json.loads((path.parent / order_match.OBSERVED_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        observed = None
    if not isinstance(observed, dict):
        return f"주문서 관측값 파일({order_match.OBSERVED_FILENAME})이 없거나 읽히지 않는다"
    aliases = order_match.load_aliases(aliases_path)
    reasons: list[str] = []
    for spec in specs:
        reasons.extend(order_match.match_order(spec, observed, aliases)[1])
    return ", ".join(reasons)


def any_approved(ledger: dict[str, Any]) -> bool:
    return ledger.get("status") == "active" and any(
        isinstance(s, dict) and s.get("approved") for s in ledger.get("steps") or []
    )


def render(ledger: dict[str, Any]) -> str:
    marks = {PENDING: " ", RUNNING: ">", DONE: "v", FAILED: "x", SKIPPED: "-"}
    lines = []
    for step in ledger.get("steps") or []:
        flag = ""
        if step.get("approval"):
            flag = " [승인됨]" if step.get("approved") else " [승인 필요]"
        note = f" : {step['note']}" if step.get("note") else ""
        mark = marks.get(step.get("status"), "?")
        lines.append(f"[{mark}] {step.get('n')}. {step.get('do')} ({step.get('tool')}){flag}{note}")
    lines.append(f"상태 : {ledger.get('status')} / 재계획 {ledger.get('replans', 0)}/{MAX_REPLANS}")
    return "\n".join(lines)


def command_prefix(path: Path) -> str:
    return " ".join(shlex.quote(p) for p in (sys.executable, str(HOOK_SCRIPT), "--ledger", str(path)))


class StepError(Exception):
    """A refused command; the message is shown to the model."""


def _step(ledger: dict[str, Any], n: int) -> dict[str, Any]:
    for step in ledger.get("steps") or []:
        if isinstance(step, dict) and step.get("n") == n:
            found: dict[str, Any] = step
            return found
    raise StepError(f"{n}단계가 없다")


def cmd_start(ledger: dict[str, Any], n: int) -> str:
    if ledger.get("status") != "active":
        raise StepError(f"장부 상태가 {ledger.get('status')} 이다. 멈추고 보고한다")
    step = _step(ledger, n)
    earlier = [s for s in ledger["steps"] if s["n"] < n and s.get("status") not in FINISHED]
    if earlier:
        raise StepError(f"{earlier[0]['n']}단계가 끝나지 않았다. 순서대로 진행한다")
    if step.get("approval") and not step.get("approved"):
        raise StepError(
            f"{n}단계는 소유자 승인이 필요하다. 지금 멈추고 승인을 구한다. "
            "승인은 소유자의 다음 말에서 approve 로 기록한다"
        )
    step["status"] = RUNNING
    step["started_at"] = time.time()
    return f"{n}단계 시작 : {step['do']}"


def cmd_done(ledger: dict[str, Any], n: int, note: str) -> str:
    step = _step(ledger, n)
    if step.get("status") != RUNNING:
        raise StepError(f"{n}단계는 시작되지 않았다. start {n} 을 먼저 부른다")
    step["status"] = DONE
    step["note"] = note[:200]
    step["finished_at"] = time.time()
    nxt = next_step(ledger)
    if nxt is None:
        ledger["status"] = "done"
        return f"{n}단계 완료. 모든 단계가 끝났다"
    tail = " (승인 필요 : 여기서 멈추고 승인을 구한다)" if nxt.get("approval") and not nxt.get("approved") else ""
    return f"{n}단계 완료. 다음 {nxt['n']}단계 : {nxt['do']}{tail}"


def cmd_approve(ledger: dict[str, Any], env: dict[str, str] | os._Environ[str]) -> str:
    if (env.get("TURN_TIER") or "").strip() not in OWNER_TIERS:
        raise StepError("승인은 소유자 턴에서만 기록한다")
    turn = (env.get("TURN_ID") or "").strip()
    if not turn or turn == ledger.get("turn"):
        raise StepError("계획을 세운 턴에서는 승인할 수 없다. 답을 끝내고 소유자의 다음 말을 기다린다")
    step = waiting_approval(ledger)
    if step is None:
        raise StepError("승인을 기다리는 단계가 없다")
    step["approved"] = True
    step["approved_turn"] = turn
    ledger["approved_turn"] = turn
    return f"{step['n']}단계 승인 기록 : {step['do']}"


def cmd_cancel(ledger: dict[str, Any]) -> str:
    ledger["status"] = "cancelled"
    return "남은 단계를 취소했다"


APPROVAL_RULE = (
    "- approval : 결제·구매 확정·송금, 제3자에게 가는 발송(메일, 다른 채널 메시지), 파일·데이터 삭제 단계만 true 다. "
    "조회, 입력, 페이지 이동, 로그인, git 커밋과 push 는 false 다\n"
)


def _replan_prompt(ledger: dict[str, Any], failed: dict[str, Any], reason: str) -> str:
    done = [f"- {s['n']}. {s['do']} : {s.get('note') or '완료'}" for s in ledger["steps"] if s.get("status") == DONE]
    skills = "\n".join(f"- {s['name']} : {s.get('description', '')}" for s in ledger.get("skills") or [])
    return (
        "너는 슬랙 업무 봇의 단계 재계획만 한다. 도구는 없다. JSON 으로만 답한다.\n"
        "[요청]의 남은 일을 작고 순서 있는 단계로 다시 나눈다. 끝난 단계는 다시 넣지 않는다.\n"
        "- do : 한 단계에 행동 하나. 예: 로그인 페이지 열기, 사번 입력, 수량 2 입력\n"
        "- tool : 쓸 도구나 스킬 이름. [쓸 수 있는 도구]에서 고른다\n"
        + APPROVAL_RULE +
        "- 실패 원인을 피하는 다른 방법을 먼저 넣는다. 같은 방법을 되풀이하지 않는다\n"
        f"[쓸 수 있는 도구]\n{skills or '- 확인 필요'}\n"
        f"[끝난 단계]\n{chr(10).join(done) or '- 없음'}\n"
        f"[실패한 단계] {failed['n']}. {failed['do']} ({failed.get('tool')})\n[실패 사유] {reason}\n"
        f"[요청]\n{ledger.get('request', '')}\n"
    )


STEP_SCHEMA = {
    "type": "array",
    "maxItems": STEPS_MAX,
    "items": {
        "type": "object",
        "properties": {"do": {"type": "string"}, "tool": {"type": "string"}, "approval": {"type": "boolean"}},
        "required": ["do", "tool", "approval"],
    },
}


def _call_replanner(prompt: str) -> list[dict[str, Any]]:
    schema = {"type": "object", "properties": {"steps": STEP_SCHEMA}, "required": ["steps"]}
    cmd = [
        shutil.which("claude") or os.path.expanduser("~/.local/bin/claude"),
        "--model", os.environ.get(REPLAN_MODEL_ENV) or DEFAULT_REPLAN_MODEL, "--tools", "",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "",
        "--output-format", "json", "--json-schema", json.dumps(schema),
    ]
    proc = run_claude(
        cmd, input_text=prompt, timeout=REPLAN_TIMEOUT_SEC, env={**os.environ, **ONE_SHOT_JUDGE_ENV},
    )
    result = result_event(proc.stdout or "")
    if not isinstance(result, dict) or result.get("is_error"):
        raise StepError("재계획 호출이 실패했다")
    out = result.get("structured_output")
    return clean_steps(out.get("steps") if isinstance(out, dict) else None)


def cmd_fail(ledger: dict[str, Any], n: int, reason: str, *, replanner: Any = _call_replanner) -> str:
    step = _step(ledger, n)
    step["status"] = FAILED
    step["note"] = reason[:200]
    if ledger.get("replans", 0) >= MAX_REPLANS:
        ledger["status"] = "halted"
        return (
            f"{n}단계 실패. 재계획 상한 {MAX_REPLANS}회에 닿았다. "
            "더 시도하지 말고 멈춰서 실패 단계와 사유를 보고한다"
        )
    ledger["replans"] = ledger.get("replans", 0) + 1
    try:
        fresh = replanner(_replan_prompt(ledger, step, reason))
    except (StepError, subprocess.SubprocessError, OSError) as exc:
        ledger["status"] = "halted"
        return f"{n}단계 실패. 재계획을 만들지 못했다({exc}). 멈춰서 보고한다"
    if not fresh:
        ledger["status"] = "halted"
        return f"{n}단계 실패. 재계획이 비었다. 멈춰서 보고한다"
    kept = [s for s in ledger["steps"] if s.get("status") in FINISHED]
    history = ledger.setdefault("failed_steps", [])
    history.append({k: step.get(k) for k in ("do", "tool", "note")})
    for i, new in enumerate(fresh, start=len(kept) + 1):
        new["n"] = i
    ledger["steps"] = kept + fresh
    return f"{n}단계 실패. 남은 단계를 다시 계획했다 ({ledger['replans']}/{MAX_REPLANS})\n" + render(ledger)


def cmd_hold(
    path: Path, what: str, env: dict[str, str] | os._Environ[str], order: dict[str, Any] | None = None,
) -> tuple[int, str]:
    """A one-step approval ledger for a risky click the plan did not foresee.

    --approved only works with an approved ledger step; with no ledger, this command
    creates the approval step, ends the answer, and the next owner message approves it.
    An ``order`` spec is kept on the step; the gate then matches it to the observed values.
    """
    current = read(path)
    if current is not None and current.get("status") == "active":
        return 3, "거부 : 진행 중인 장부가 있다. show 로 보고 그 장부의 승인 단계를 따른다"
    if not what.strip():
        return 3, "거부 : 사용법 : hold <승인받을 동작. 무엇을 얼마에 어디로>"
    steps = clean_steps([{"do": what, "tool": "browser", "approval": True}])
    if order:
        steps[0]["order"] = order
    create(path, steps, request=what, turn=(env.get("TURN_ID") or "").strip(), skills=[])
    return 0, (
        f"승인 대기 단계를 만들었다 : 1. {steps[0]['do']}. "
        "지금 멈추고 승인할 내용을 적어 답하고 [[ASK]] 를 붙인다"
    )


def run_command(path: Path, argv: list[str], env: dict[str, str] | os._Environ[str] | None = None) -> tuple[int, str]:
    env = env if env is not None else os.environ
    if argv and argv[0] == "hold":
        rest = argv[1:]
        order: dict[str, Any] | None = None
        if ORDER_FLAG in rest:
            i = rest.index(ORDER_FLAG)
            try:
                order = order_match.clean_spec(json.loads(rest[i + 1]))
            except (IndexError, ValueError):
                order = None
            if not order:
                keys = ", ".join(order_match.SPEC_KEYS)
                return 3, f"거부 : {ORDER_FLAG} 뒤에 주문서 기준 JSON(키 : {keys})이 필요하다"
            rest = rest[:i] + rest[i + 2:]
        return cmd_hold(path, " ".join(rest), env, order)
    ledger = read(path)
    if ledger is None:
        return 1, "단계 장부가 없다"
    name = argv[0] if argv else "show"
    try:
        if name == "show":
            return 0, render(ledger)
        if name in ("start", "done", "fail"):
            if len(argv) < 2 or not argv[1].isdigit():
                raise StepError(f"사용법 : {name} <단계 번호>")
            n, text = int(argv[1]), " ".join(argv[2:]).strip()
            if name == "start":
                out = cmd_start(ledger, n)
            elif name == "done":
                out = cmd_done(ledger, n, text)
            else:
                out = cmd_fail(ledger, n, text or "사유 없음")
        elif name == "approve":
            out = cmd_approve(ledger, env)
        elif name == "cancel":
            out = cmd_cancel(ledger)
        else:
            raise StepError(f"모르는 명령 : {name}")
    except StepError as exc:
        return 3, f"거부 : {exc}"
    _write(path, ledger)
    return 0, out


_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
#: Commands whose arguments are text, never the browser skill's flag.
TEXT_ONLY_HEADS = frozenset({"git", "echo", "printf", "grep", "rg"})


def _approved_click(command: str) -> bool:
    """The browser skill's approved flag on a browser command, not the word in a commit message."""
    if "browser" not in command and "$B" not in command:
        return False
    body = hookkit.strip_heredocs(command)
    for segment in hookkit.split_segments(body):
        tokens = [t for t in hookkit.words(segment) if not _ASSIGNMENT.match(t)]
        if tokens and tokens[0].rsplit("/", 1)[-1] in TEXT_ONLY_HEADS:
            continue
        if APPROVED_FLAG in tokens:
            return True
    return any(_approved_click(inner) for inner in hookkit.inner_shell_cmds(body))


def _keypad_segments(command: str, gated: tuple[str, ...]) -> list[list[str]]:
    """Token lists of the shell segments that run a gated payment command of the browser skill."""
    if not gated or ("browser" not in command and "$B" not in command and "${B}" not in command):
        return []
    body = hookkit.strip_heredocs(command)
    found: list[list[str]] = []
    for segment in hookkit.split_segments(body):
        tokens = [t for t in hookkit.words(segment) if not _ASSIGNMENT.match(t)]
        if not tokens or tokens[0].rsplit("/", 1)[-1] in TEXT_ONLY_HEADS:
            continue
        if any(name in tokens for name in gated):
            found.append(tokens)
    for inner in hookkit.inner_shell_cmds(body):
        found.extend(_keypad_segments(inner, gated))
    return found


def gated_command_name(command: str, config: payment_config.PaymentGuardConfig) -> str:
    """The configured gated command a call runs; "" when it runs none."""
    segments = _keypad_segments(command, config.gated_commands)
    return next((n for tokens in segments for n in config.gated_commands if n in tokens), "")


def keypad_denial(
    ledger: dict[str, Any] | None, command: str, config: payment_config.PaymentGuardConfig | None = None,
) -> tuple[str, str]:
    """(reason, rule) when a gated payment command lacks an approved running step that carries
    an order spec with every configured order key; ("", "") otherwise, and always when no
    command is gated (settings.payment_guard.gated_commands)."""
    config = config or payment_config.PaymentGuardConfig()
    segments = _keypad_segments(command, config.gated_commands)
    if not segments:
        return "", ""
    name = gated_command_name(command, config)
    if ledger is None or ledger.get("status") != "active":
        return (
            f"{name} 은 승인된 단계 안에서만 쓴다. 지금 실행 중인 단계가 없다. "
            "`hold --order <상품·금액·배송지·카드 JSON> <내용>` 으로 승인 단계를 만들고 소유자 승인을 기다린다"
        ), "keypad_without_step"
    if not all(APPROVED_FLAG in tokens for tokens in segments):
        return f"{name} 은 --approved 와 함께만 실행한다", "keypad_without_approved_flag"
    for step in ledger.get("steps") or []:
        if not (isinstance(step, dict) and step.get("approved") and step.get("status") not in FINISHED):
            continue
        order = step.get("order")
        if isinstance(order, dict) and all(order.get(k) not in (None, "") for k in config.order_keys):
            return "", ""
    keys = ", ".join(config.order_keys)
    return (
        f"{name} 은 주문 기준({keys})이 모두 적힌 승인 단계에서만 쓴다. 그런 승인 단계가 없다"
    ), "keypad_without_order_spec"


_PYTHON_NAME = re.compile(r"python(?:3(?:\.\d+)?)?")
_QUOTED_OR_ESCAPED = re.compile(r"""\\.|'[^']*'|"(?:\\.|[^"\\])*\"""", re.DOTALL)
_HARMLESS_REDIRECT = re.compile(r"\d*>&\d|(?:\d*|&)>>?\s*/dev/null(?![^\s])")


def _is_ledger_segment(segment: str, cwd: str | None) -> bool:
    """``<python> <this script> ...`` and nothing else: no environment assignment, which
    could forge the approving turn, and no redirect that writes a file."""
    try:
        words = shlex.split(segment)
    except ValueError:
        # Cut at a substitution inside quotes: the command also runs something else.
        return False
    if len(words) < 2 or (words[0] != sys.executable and not _PYTHON_NAME.fullmatch(words[0])):
        return False
    script = hookkit.resolve(words[1], cwd)
    if script is None or os.path.realpath(script) != str(HOOK_SCRIPT):
        return False
    return ">" not in _HARMLESS_REDIRECT.sub(" ", _QUOTED_OR_ESCAPED.sub("q", segment))


def _without_ledger_commands(command: str, cwd: str | None) -> str:
    """``command`` with each ledger command replaced by ``true``, so the rest is judged
    on its own; "" when it runs nothing but ledger commands."""
    kept: list[str] = []
    position = cursor = ledger_count = 0
    segments = hookkit.command_segments(command, cwd)
    for segment in segments:
        start = command.find(segment.text, cursor)
        cursor = start + len(segment.text)
        if _is_ledger_segment(segment.text, segment.cwd):
            kept += [command[position:start], "true "]
            position = cursor
            ledger_count += 1
    if ledger_count and ledger_count == len(segments):
        return ""
    return "".join([*kept, command[position:]])


#: Without one of these, a lookup such as grep that merely contains the word is not blocked.
INTERPRETERS = ("node", "python", "python3", "npx", "deno", "bun", "tsx")
#: Files under these are skill and bot code; editing them is not blocked.
CODE_HOMES = ("/skills/installed/", "/slack-cli-agent/")


def _runs_script(command: str) -> bool:
    """An interpreter, or a script file run as the command of a segment."""
    for segment in re.split(r"[;&|\n]+", command):
        words = segment.split()
        if not words:
            continue
        head = words[0].rsplit("/", 1)[-1]
        if head in INTERPRETERS or head.endswith((".mjs", ".cjs", ".js", ".py")):
            return True
    return False


#: Instead of blocking dangerous actions one by one, block everything outside the allow list while a ledger is running.
STEP_BASH_HEADS = frozenset({
    "browser.mjs", "vault.sh", "$B", "$V", "ls", "cat", "head", "tail", "grep", "rg", "wc", "echo",
    "printf", "date", "pwd", "true", "test", "[",
})


STEP_GIT_READS = frozenset({"status", "log", "diff"})
#: Agent workers that only look things up.
STEP_AGENTS = frozenset({"executor", "advisor", "lookup", "probe", "verifier", "gemini"})


def _writes_file(segment: str) -> bool:
    """An output redirect to a file; ``2>&1`` and ``/dev/null`` are not."""
    tokens = segment.split()
    for i, token in enumerate(tokens):
        m = re.match(r"^(?:\d*|&)>>?(.*)$", token)
        if not m:
            continue
        target = m.group(1) or (tokens[i + 1] if i + 1 < len(tokens) else "")
        if not target.startswith("&") and target.strip("\"'") != "/dev/null":
            return True
    return False


def _git_read_only(args: list[str]) -> bool:
    rest = list(args)
    while rest and rest[0].startswith("-"):
        rest = rest[2:] if rest[0] in ("-C", "-c") else rest[1:]
    return bool(rest) and rest[0] in STEP_GIT_READS and not any(a.startswith("--output") for a in rest)


UPLOAD_SCRIPT_TAIL = "/skills/installed/slack-upload/scripts/slackupload.py"


def _upload_script_call(words: list[str], segment: str, state_dir: str, assigned: bool) -> bool:
    """``python3 [-I] <state dir>/skills/installed/slack-upload/scripts/slackupload.py ...`` and nothing else."""
    if assigned or "`" in segment or "$(" in segment:
        return False
    if not words or words[0].rsplit("/", 1)[-1] != "python3":
        return False
    rest = words[1:]
    if rest[:1] == ["-I"]:
        rest = rest[1:]
    if not rest:
        return False
    allowed = {"$SCA_STATE_DIR" + UPLOAD_SCRIPT_TAIL, "${SCA_STATE_DIR}" + UPLOAD_SCRIPT_TAIL}
    if state_dir.startswith("/"):
        allowed.add(state_dir.rstrip("/") + UPLOAD_SCRIPT_TAIL)
    return rest[0] in allowed


def _step_bash_ok(command: str, env: Mapping[str, str] | None = None) -> bool:
    state_dir = ((env if env is not None else os.environ).get("SCA_STATE_DIR") or "").strip()
    for segment in hookkit.split_segments(hookkit.strip_heredocs(command)):
        if _writes_file(segment):
            return False
        words = hookkit.words(segment)
        assigned = bool(words) and bool(_ASSIGNMENT.match(words[0]))
        while words and _ASSIGNMENT.match(words[0]):
            words = words[1:]
        if not words:
            continue
        if _upload_script_call(words, segment, state_dir, assigned):
            continue
        head = words[0].strip("\"'")
        base = head.rsplit("/", 1)[-1]
        if base == "node" and len(words) > 1 and words[1].endswith("browser.mjs"):
            continue
        if base == "git":
            if _git_read_only(words[1:]):
                continue
            return False
        if base not in STEP_BASH_HEADS and head not in STEP_BASH_HEADS:
            return False
    return True


def _script_text(command: str) -> str:
    """Contents of script files the command names, so a script written in one
    call and run in the next is still read."""
    out = []
    for word in command.split():
        word = word.strip("\"';")
        # The ledger script names the browser APIs it looks for; reading it would deny its own calls.
        if os.path.realpath(word) == str(HOOK_SCRIPT):
            continue
        if word.endswith((".mjs", ".cjs", ".js", ".py", ".ts")) and not word.endswith("browser.mjs"):
            with contextlib.suppress(OSError):
                out.append(Path(word).read_text(encoding="utf-8", errors="replace")[:200_000])
    return " ".join(out)


def _window(text: str, start: int, end: int, width: int = 80) -> str:
    """Up to ``width`` characters of ``text`` around ``start:end``."""
    begin = max(0, start - max(0, width - (end - start)) // 2)
    return text[begin:begin + width]


#: Commands that search or record text; what they carry is data, not code.
DATA_HEADS = frozenset({"grep", "egrep", "fgrep", "rg", "ag", "git"})


def _segment_head(segment: str) -> str:
    words = [w for w in hookkit.words(segment) if not _ASSIGNMENT.match(w)]
    return words[0].strip("\"'").rsplit("/", 1)[-1] if words else ""


def _data_only_segment(segment: str) -> bool:
    return _segment_head(segment) in DATA_HEADS


def _redirect_targets(segment: str) -> list[str]:
    tokens = segment.split()
    targets = []
    for i, token in enumerate(tokens):
        m = re.match(r"^(?:\d*|&)>>?(.*)$", token)
        if not m:
            continue
        target = m.group(1) or (tokens[i + 1] if i + 1 < len(tokens) else "")
        if not target.startswith("&") and target.strip("\"'") != "/dev/null":
            targets.append(target.strip("\"'"))
    return targets


def _writes_code_file(segment: str) -> bool:
    """A redirect to a non-prose file, or a heredoc fed to something other than cat."""
    targets = _redirect_targets(segment)
    if any(not t.lower().endswith(PROSE_SUFFIXES) for t in targets):
        return True
    return "<<" in segment and not targets and _segment_head(segment) != "cat"


#: Editing source through an inline script or in-place sed.
_SOURCE_EDIT = re.compile(
    r"""open\([^)]*['"][wa]b?['"]|\.write_text\(|\.write\(|\bsed\s+(?:-\w+\s+)*-\w*i|\bperl\s+(?:-\w+\s+)*-\w*i"""
)
#: Python that drives a browser when run; the same names inside a JS string are data.
_PY_BROWSER_RUN = re.compile(
    r"\b(?:sync_playwright|async_playwright|connect_over_cdp)\(|^\s*(?:import|from)\s+(?:playwright|pyppeteer)\b",
    re.MULTILINE,
)
_SCRIPT_SUFFIXES = (".mjs", ".cjs", ".js", ".py", ".ts")


def _edits_code_home(command: str) -> bool:
    """The command rewrites source under CODE_HOMES instead of driving a browser."""
    if not _SOURCE_EDIT.search(command) or _PY_BROWSER_RUN.search(command):
        return False
    outside = hookkit.strip_heredocs(command)
    if DIRECT_BROWSER_USE.search(outside.lower()) or CDP_CONTEXT.search(outside.lower()):
        return False
    segments = hookkit.command_segments(outside, None)
    for segment in segments:
        head = segment.words[0].rsplit("/", 1)[-1] if segment.words else ""
        if head in INTERPRETERS and any(w.endswith(_SCRIPT_SUFFIXES) for w in segment.words[1:]):
            return False
    return any(
        (segment.cwd is not None and any(home in segment.cwd.rstrip("/") + "/" for home in CODE_HOMES))
        or any(home in word for home in CODE_HOMES for word in segment.words)
        for segment in segments
    )


_RUNS_OTHER_CODE = re.compile(r"\b(?:subprocess|os\.system|os\.exec\w*|exec|eval|__import__|importlib)\b")
_CODE_PATH_LITERAL = re.compile(r"""['"][^'"\s]+\.(?:mjs|cjs|js|py|ts|sh)['"]""")
_PROSE_PATH_LITERAL = re.compile(r"""['"][^'"\s]+\.(?:md|markdown|txt|rst)['"]""")


def _writes_prose_only(command: str) -> bool:
    """A python script that only edits notes (.md, .txt): the browser API names
    in it are text being written, not calls."""
    if _PY_BROWSER_RUN.search(command) or _RUNS_OTHER_CODE.search(command):
        return False
    segments = hookkit.command_segments(hookkit.strip_heredocs(command), None)
    heads = [s.words[0].rsplit("/", 1)[-1] for s in segments if s.words]
    others = set(INTERPRETERS) - {"python", "python3"}
    if not any(h in ("python", "python3") for h in heads) or any(h in others for h in heads):
        return False
    return bool(_PROSE_PATH_LITERAL.search(command)) and not _CODE_PATH_LITERAL.search(command)


#: ``cat`` with a quoted delimiter into a pytest file; the shell expands nothing in the body.
_TEST_FILE_HEREDOC = re.compile(
    r"""^(?P<open>(?:[^\n]*(?:&&|;)[ \t]*)?cat[ \t]+>>?[ \t]*(?:[^\s;&|<>$`'"]*/)?test_\w+\.py"""
    r"""[ \t]*<<[ \t]*(?P<quote>['"])(?P<end>\w+)(?P=quote)[ \t]*\n)"""
    r"""(?P<body>.*?)(?P<close>^(?P=end)$)""",
    re.MULTILINE | re.DOTALL,
)


def _without_string_literals(match: re.Match[str]) -> str:
    """The heredoc with its Python string literals emptied; unchanged when the body may run them."""
    body = match["body"]
    if _RUNS_OTHER_CODE.search(body):
        return match[0]
    try:
        tree = ast.parse(body)
    except (SyntaxError, ValueError):
        return match[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            node.value = ""
    return f"{match['open']}{ast.unparse(tree)}\n{match['close']}"


_PY_INLINE = re.compile(r"^\s*python3?\s+-c\s+(?P<q>['\"])(?P<code>(?:(?!(?P=q)).)*)(?P=q)\s*(?:2>&1\s*)?$", re.DOTALL)
_PY_PROBE_IMPORT = re.compile(r"^\s*import\s+playwright\b[\w\s,]*$", re.MULTILINE)
_PY_DRIVES_BROWSER = re.compile(
    r"sync_api|async_api|playwright\.\w+\.|chromium|firefox|webkit|launch|connect|\.start\(|__import__"
    r"|exec|eval|subprocess|os\.system",
    re.IGNORECASE,
)


def _is_install_probe(command: str) -> bool:
    """An inline ``python3 -c`` that imports playwright only to print its version or path."""
    match = _PY_INLINE.match(command)
    if not match:
        return False
    code = match["code"]
    if not _PY_PROBE_IMPORT.search(code.replace(";", "\n")) or _PY_DRIVES_BROWSER.search(code):
        return False
    return not _SOURCE_EDIT.search(code)


def _direct_browser_match(tool: str, tool_input: dict[str, Any], command: str) -> str | None:
    """Text around the browser-driving code the call writes or runs, or None."""
    if tool == "Bash":
        if _is_install_probe(command):
            return None
        # # When saving and running are called separately, the run command carries no marker.
        # # ``2>&1`` and ``/dev/null`` leave no file.
        # Heredoc bodies and comments are not segments, so cut the data-only
        # segments out of the raw text instead of rebuilding it.
        # Test data naming browser code is not a browser script.
        command = _TEST_FILE_HEREDOC.sub(_without_string_literals, command)
        kept = []
        body = command
        for segment in hookkit.split_segments(command):
            if _data_only_segment(segment):
                body = body.replace(segment, " ", 1)
            else:
                kept.append(segment)
        if _edits_code_home(command) or _writes_prose_only(command):
            return None
        writes_file = any(_writes_code_file(segment) for segment in kept)
        if not _runs_script(body) and not writes_file:
            return None
        text = body + " " + _script_text(command)
    elif tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        target = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        if any(home in target for home in CODE_HOMES) or target.lower().endswith(PROSE_SUFFIXES):
            return None
        text = " ".join(str(tool_input.get(k) or "") for k in ("content", "new_string", "new_source", "edits"))
    else:
        return None
    lowered = text.lower()
    found = DIRECT_BROWSER_USE.search(lowered) or CDP_CONTEXT.search(lowered)
    return _window(lowered, found.start(), found.end()) if found else None


#: Other bots' installed browser skill, one dot-directory under HOME.
BROWSER_SKILL_GLOB = ".*/skills/installed/browser/SKILL.md"


def find_browser_skill(env: Mapping[str, str]) -> Path | None:
    """The browser skill's SKILL.md to name in the deny reason: this bot's own
    copy first, then the most recently edited copy another bot keeps (sim
    homes left out). Looked up each time rather than written into the
    reason, so a moved skill is never named at a stale path."""
    candidates: list[Path] = []
    own = (env.get("SCA_STATE_DIR") or "").strip()
    if own:
        candidates.append(Path(own) / "skills" / "installed" / "browser" / "SKILL.md")
    home = Path(env.get("HOME") or os.path.expanduser("~"))
    others: list[tuple[float, Path]] = []
    with contextlib.suppress(OSError):
        for skill_md in home.glob(BROWSER_SKILL_GLOB):
            if skill_md.parts[-5].endswith("-sim"):
                continue
            with contextlib.suppress(OSError):
                others.append((skill_md.stat().st_mtime, skill_md))
    candidates += [p for _, p in sorted(others, key=lambda t: t[0], reverse=True)]
    return next((p for p in candidates if p.is_file()), None)


def _step_tool_ok(tool: str, tool_input: dict[str, Any], command: str, env: Mapping[str, str]) -> bool:
    if tool == "Bash":
        return _step_bash_ok(command, env)
    if tool == "Agent":
        return tool_input.get("subagent_type") in STEP_AGENTS
    return False


SIBLING_LEDGERS_MAX = 8


def turn_shared_ledger(path: Path, turn: str) -> tuple[Path, dict[str, Any]] | None:
    """Newest sibling ledger whose step was approved in ``turn`` (worker sessions have no ledger of their own)."""
    if not turn:
        return None
    try:
        siblings = sorted(
            (p for p in path.parent.glob("*.plan.steps.json") if p != path),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return None
    for sibling in siblings[:SIBLING_LEDGERS_MAX]:
        other = read(sibling)
        if other and other.get("status") == "active" and other.get("approved_turn") == turn and any_approved(other):
            return sibling, other
    return None


def _resolve_ledger_for_approved_click(
    path: Path, ledger: dict[str, Any] | None, command: str, env: Mapping[str, str]
) -> tuple[Path, dict[str, Any] | None]:
    """Fall back to the turn-shared ledger for an approved click when the own ledger has no approval."""
    if _approved_click(command) and (ledger is None or not any_approved(ledger)):
        shared = turn_shared_ledger(path, (env.get("TURN_ID") or "").strip())
        if shared is not None:
            return shared
    return path, ledger


def _judged_call(data: dict[str, Any]) -> tuple[str, dict[str, Any], str] | None:
    """(tool, input, Bash command) with the ledger commands taken out; None for a call
    that runs nothing else."""
    tool = str(data.get("tool_name") or "")
    raw_input = data.get("tool_input")
    tool_input: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}
    command = str(tool_input.get("command") or "") if tool == "Bash" else ""
    if not command:
        return tool, tool_input, ""
    rest = _without_ledger_commands(command, str(data.get("cwd") or "") or None)
    return (tool, {**tool_input, "command": rest}, rest) if rest else None


def gate_detail(data: dict[str, Any], env: Mapping[str, str] | None = None) -> tuple[str, str, str]:
    """(deny reason, rule id, matched text); the reason is "" to let the call through."""
    env = env if env is not None else os.environ
    transcript = data.get("transcript_path")
    if not transcript:
        return "", "", ""
    path = ledger_path(transcript)
    ledger = read(path)
    call = _judged_call(data)
    if call is None:
        return "", "", ""
    tool, tool_input, command = call
    browser_match = _direct_browser_match(tool, tool_input, command)
    if browser_match is not None:
        skill_md = find_browser_skill(env)
        if skill_md is None:
            return (
                "브라우저를 직접 다루는 스크립트는 쓰거나 실행하지 않는다. browser 스킬 명령(browser.mjs)으로 "
                "해야 하는데 그 스킬이 이 봇과 다른 봇의 스킬 폴더(<상태 폴더>/skills/installed/browser)에 없다. "
                "스크립트로 대신하지 말고 멈춰 browser 스킬 설치가 필요하다고 보고한다"
            ), "direct_browser_script", browser_match
        return (
            "브라우저를 직접 다루는 스크립트는 쓰거나 실행하지 않는다. browser 스킬 명령(browser.mjs)으로 "
            f"한 동작씩 한다. 먼저 {skill_md} 명령표를 읽는다. 실행은 "
            f"node {skill_md.parent / 'scripts' / 'browser.mjs'} <명령> 이다. 필요한 동작이 명령표에 없으면 "
            "browser.mjs 에 그 명령을 추가하고 SKILL.md 명령표와 frontmatter description 에 적은 뒤 그 경로로 "
            "한다. 스킬로 안 되면 멈추고 막힌 동작과 화면을 보고한다"
        ), "direct_browser_script", browser_match
    path, ledger = _resolve_ledger_for_approved_click(path, ledger, command, env)
    if command:
        config = payment_config.PaymentGuardConfig.from_env(env)
        keypad_reason, keypad_rule = keypad_denial(ledger, command, config)
        if keypad_reason:
            return keypad_reason, keypad_rule, gated_command_name(command, config)
    if ledger is None or ledger.get("status") != "active":
        if command and _approved_click(command):
            return (
                "승인된 단계가 없어 --approved 를 쓸 수 없다. 결제·주문 확정·발송·삭제는 소유자 승인 뒤에만 한다. "
                f"`{command_prefix(path)} hold <무엇을 얼마에 어디로>` 로 승인 단계를 만들고, "
                "지금 멈춰 승인할 내용을 적어 답한 뒤 [[ASK]] 를 붙인다"
            ), "approved_without_step", APPROVED_FLAG
        return "", "", ""
    if command and _approved_click(command) and not any_approved(ledger):
        return (
            "승인된 단계가 없어 --approved 를 쓸 수 없다. 결제·발송·삭제는 소유자가 다음 말로 승인한 뒤 "
            "approve 를 기록하고 진행한다. 지금은 멈추고 승인을 구한다"
        ), "approved_without_approval", APPROVED_FLAG
    if command and _approved_click(command):
        mismatch = order_mismatch(path, ledger, order_match.aliases_path(env.get("SCA_STATE_DIR")))
        if mismatch:
            return (
                f"주문서 대조 실패 : {mismatch}. 승인된 내용과 화면 값이 다르다. 클릭하지 말고 "
                "멈춰서 소유자에게 차이를 보고한다"
            ), "order_mismatch", APPROVED_FLAG
    turn = (env.get("TURN_ID") or "").strip()
    # Ahead of the allow list: while approval is pending there is no running step to mark failed.
    step = waiting_approval(ledger)
    if step is not None and tool not in READ_TOOLS and (not turn or turn == ledger.get("turn")):
        return (
            f"{step['n']}단계 '{step['do']}' 는 소유자 승인이 필요하다. 이 턴에서는 더 진행하지 않는다. "
            "지금까지 한 단계와 승인할 내용을 적어 답하고 답 끝에 [[ASK]] 를 붙인다"
        ), "step_waiting_approval", f"step={step['n']}"
    # Other request turns that arrive while approval is pending are not blocked.
    running = not turn or turn in (ledger.get("turn"), ledger.get("approved_turn"))
    if running and tool not in READ_TOOLS and not _step_tool_ok(tool, tool_input, command, env):
        return (
            "단계 실행 중에는 장부 명령, browser·vault 스킬 명령, 읽기 도구, executor 만 쓴다. "
            "curl, 직접 스크립트, 다른 명령으로 단계를 대신하지 않는다. 스킬로 안 되면 fail 로 기록한다"
        ), "step_tool_not_allowed", f"tool={tool} cmd={command[:60]}"
    return "", "", ""


def check(call: hookkit.Call) -> hookkit.GuardResult | None:
    if call.env.get("SCA_VERIFY_NESTED"):
        return None
    reason, rule_id, match = gate_detail(call.data, call.env)
    return hookkit.GuardResult(deny=reason, rule_id=rule_id, match=match) if reason else None


def gate(data: dict[str, Any], env: Mapping[str, str] | None = None) -> str:
    """The deny reason, or "" to let the call through."""
    return gate_detail(data, env)[0]


def gate_main() -> int:
    return hookkit.serve([hookkit.Guard(NAME, check)])


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[1] == "--gate":
        return gate_main()
    if len(argv) >= 3 and argv[1] == "--ledger":
        code, out = run_command(Path(argv[2]), argv[3:])
        print(out)
        return code
    print("사용법 : plan_steps.py --ledger <경로> show|start N|done N [메모]|fail N 사유|approve|cancel")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
