#!/usr/bin/env python3
"""Link requests addressed to claude-code-sca on the agent bus to GitHub issues.

    tools/agent_bus_issue_bridge.py [--dry-run] [--limit N] [--state FILE] [--legacy-state FILE] [--gh-repo OWNER/NAME]

Reads recent bus messages with `agent-bus read` (its text output is the only stable surface; `inbox`
advances a shared cursor and would starve other readers). For each message whose TO names the target:

- a message citing an existing issue as #N gets a comment on it;
- any other message gets a new issue;
- progress reports (own sender, or a body starting with "[sca") are skipped.

The repository is public: titles and bodies hold fixed wording, the message ts and its time only.
Nothing the message says is sent, so the request itself is looked up on the bus by ts.

Handled message timestamps are kept in a state file, and every issue and comment carries the ts, so
a rerun never repeats an action. Open and closed issues are searched.

Outside --dry-run the run ends with owner_report, which sends the owner a Slack DM about GitHub state,
even when the bus or the bridging failed. Bus message text is not part of it.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import owner_report

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.storage.atomic_file import write_text_atomic

TARGET = "claude-code-sca"
GH_REPO = "tael/slack-cli-agent"
PRIORITY_LABEL = "P1"
AGENT_BUS = Path("~/.shinji/agent-share/bin/agent-bus").expanduser()
DEFAULT_STATE = Path("~/.local/state/sca/agent_bus_issue_bridge.json").expanduser()
LEGACY_STATE = Path("~/.local/state/sca/agent_bus_bd_bridge.json").expanduser()
LIST_LIMIT = 1000

_LINE = re.compile(r"^(\d+\.\d+) (\S+) -> ([^:]*): (.*)$")
_ISSUE_REF = re.compile(r"(?<![\w/&#])#(\d{1,6})\b")
_TO_SPLIT = re.compile(r"[,\s]+")

Runner = Callable[[list[str]], str]


@dataclass(frozen=True)
class BusMessage:
    ts: str
    sender: str
    to: list[str]
    body: str


def parse_line(line: str) -> BusMessage | None:
    match = _LINE.match(line.strip())
    if not match:
        return None
    ts, sender, to, body = match.groups()
    return BusMessage(ts, sender, [t.lower() for t in _TO_SPLIT.split(to.strip()) if t], body)


def is_addressed(msg: BusMessage) -> bool:
    return TARGET in msg.to


def is_progress_report(msg: BusMessage) -> bool:
    return msg.sender.lower() == TARGET or msg.body.lstrip().lower().startswith("[sca")


def cited_numbers(msg: BusMessage) -> list[int]:
    return list(dict.fromkeys(int(n) for n in _ISSUE_REF.findall(msg.body)))


def marker(ts: str) -> str:
    return f"agent-bus ts={ts}"


def note(head: str, ts: str) -> str:
    received = datetime.fromtimestamp(float(ts), KST).strftime("%Y-%m-%d %H:%M:%S")
    closing = "원문은 게시하지 않는다. 로컬 버스에서 ts 로 확인한다."
    return "\n".join([head, f"수신 시각: {received} KST", marker(ts), closing])


def pending_messages(msgs: list[BusMessage], done: dict[str, str]) -> list[BusMessage]:
    """Unhandled, addressed, non-report messages, one per ts."""
    found = {
        msg.ts: msg for msg in msgs
        if msg.ts not in done and is_addressed(msg) and not is_progress_report(msg)
    }
    return list(found.values())


def list_issues(gh: Runner) -> list[dict[str, Any]]:
    """Open and closed issues; pull requests are not included."""
    out = gh(["issue", "list", "--state", "all", "--limit", str(LIST_LIMIT), "--json", "number,title,state"])
    return list(json.loads(out))


def issue_text(gh: Runner, number: int) -> str:
    data = json.loads(gh(["issue", "view", str(number), "--json", "body,comments"]))
    return "\n".join([str(data.get("body") or ""), *(str(c.get("body") or "") for c in data["comments"])])


def create_issue(gh: Runner, title: str, body: str, label: str) -> int:
    url = gh(["issue", "create", "--title", title, "--body", body, "--label", label]).strip()
    return int(url.rsplit("/", 1)[-1])


def comment_issue(gh: Runner, number: int, body: str) -> None:
    gh(["issue", "comment", str(number), "--body", body])


def file_message(msg: BusMessage, gh: Runner) -> tuple[str, int]:
    """Writes one message unless GitHub already holds it; returns what was done and the issue number."""
    issues = list_issues(gh)
    title = f"agent-bus 요청 {msg.ts}"
    numbers = {int(i["number"]) for i in issues}
    target = next((n for n in cited_numbers(msg) if n in numbers), None)
    existing = next((int(i["number"]) for i in issues if i["title"] == title), None)
    if existing is not None:
        return "기록됨", existing
    if target is None:
        body = note("agent-bus 로 요청이 왔다.", msg.ts)
        return "생성", create_issue(gh, title, body, PRIORITY_LABEL)
    if marker(msg.ts) in issue_text(gh, target).splitlines():
        return "기록됨", target
    comment_issue(gh, target, note("agent-bus 요청이 이 이슈를 언급했다.", msg.ts))
    return "코멘트", target


def describe(exc: Exception) -> str:
    stderr = getattr(exc, "stderr", None)
    return f"{exc} {str(stderr).strip()[:300]}" if stderr else str(exc)


def load_state(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def run_bridge(
    bus_text: str, gh: Runner, state_path: Path, *, dry_run: bool, legacy_state: Path | None = None,
) -> list[str]:
    msgs = [m for m in map(parse_line, bus_text.splitlines()) if m]
    done = {**(load_state(legacy_state) if legacy_state else {}), **load_state(state_path)}
    report: list[str] = []
    for msg in pending_messages(msgs, done):
        if dry_run:
            cited = " ".join(f"#{n}" for n in cited_numbers(msg)[:1])
            report.append(f"[예행] {msg.ts} {cited + ' 코멘트' if cited else '새 이슈'}")
            continue
        try:
            kind, number = file_message(msg, gh)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            report.append(f"[실패] {msg.ts}: {describe(exc)}")
            continue
        done[msg.ts] = str(number)
        write_text_atomic(state_path, json.dumps(done, ensure_ascii=False))
        report.append(f"[{kind}] {msg.ts} #{number}")
    return report


def subprocess_runner(cmd: list[str]) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60).stdout


def gh_runner(repo: str) -> Runner:
    def gh(cmd: list[str]) -> str:
        return subprocess_runner(["gh", *cmd, "-R", repo])

    return gh


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE)
    ap.add_argument("--legacy-state", type=Path, default=LEGACY_STATE, help="이전 브리지가 처리한 메시지 기록")
    ap.add_argument("--gh-repo", default=GH_REPO)
    args = ap.parse_args(argv)
    status = 1
    try:
        status = bridge_bus(args)
    finally:
        if not args.dry_run and owner_report.report(args.gh_repo):
            status = 1
    return status


def bridge_bus(args: argparse.Namespace) -> int:
    try:
        bus_text = subprocess_runner([str(AGENT_BUS), "read", "--limit", str(args.limit)])
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"버스 조회 실패: {exc}", file=sys.stderr)
        return 1
    lines = run_bridge(
        bus_text, gh_runner(args.gh_repo), args.state, dry_run=args.dry_run, legacy_state=args.legacy_state,
    )
    print("\n".join(lines) if lines else "새로 처리할 메시지 없음")
    return 1 if any(ln.startswith("[실패]") for ln in lines) else 0


if __name__ == "__main__":
    sys.exit(main())
