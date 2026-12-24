#!/usr/bin/env python3
"""Link agent-bus requests for claude-code-sca to GitHub issues and wake threads waiting on a PR.

    tools/agent_bus_issue_bridge.py [--dry-run] [--limit N] [--state FILE] [--legacy-state FILE]
                                    [--pr-state FILE] [--gh-repo OWNER/NAME]

Reads recent bus messages with `agent-bus read` (its text output is the only stable surface; `inbox`
advances a shared cursor and would starve other readers). For each message whose TO names the target:

- a message citing an existing issue as #N gets a comment on it;
- any other message gets a new issue in the form WORKFLOW.md asks for; since the request cannot be
  quoted, whoever takes the issue first rewrites its goal and scope;
- progress reports (own sender, or a body starting with "[sca") are skipped.

The repository is public: titles and bodies hold fixed wording, the message ts and its time only.
Nothing the message says is sent, so the request itself is looked up on the bus by ts.

Handled message timestamps are kept in a state file, and every issue and comment carries the ts, so
a rerun never repeats an action. Open and closed issues are searched.

Each run also reads recent PRs. A PR opened by the repository owner whose body holds exactly one
thread line (see the PR template) gets a reply in that bus or issue board thread when it is merged (once), when
its all-green check succeeds (once per head commit) or when a trusted review arrives (once per review). The
reply holds fixed wording and the PR number only. A sent
event is recorded; a failed one is sent again on the next run.

Outside --dry-run the run ends with project_mirror, which copies issue labels to the GitHub Projects board, and
owner_report, which sends GitHub state to the owner DM and the board channel, even when the bus or the bridging
failed. Bus message text is not part of either.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import owner_report
import project_mirror

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.slack.app_registry import read_bot_token
from slack_cli_agent.storage.atomic_file import write_text_atomic

TARGET = "claude-code-sca"
GH_REPO = "tael/slack-cli-agent"
PRIORITY_LABEL = "P1"
ISSUE_LABELS = f"status:triage,{PRIORITY_LABEL}"
REQUEST_FORM = """## 목적
`#agent-bus` 로 받은 요청을 처리한다.

## 성공 기준 (DoD)
- [ ] 로컬 버스에서 원문을 확인하고, 이 본문의 목적·성공 기준·예상 범위를 공개해도 되는 말로 고쳐 씀
- [ ] 고쳐 쓴 성공 기준을 모두 확인하고 결과를 댓글로 남김

## 예상 범위
원문 확인 전이라 정해지지 않음. 착수할 때 첫 항목에서 정한다

## 접수 기록"""
DEFAULT_STATE = Path("~/.local/state/sca/agent_bus_issue_bridge.json").expanduser()
LEGACY_STATE = Path("~/.local/state/sca/agent_bus_bd_bridge.json").expanduser()
LIST_LIMIT = 1000
DEFAULT_PR_STATE = Path("~/.local/state/sca/agent_bus_pr_events.json").expanduser()
PR_LIMIT = 50
PR_SENDER = "sca-bridge"
REQUIRED_CHECK = "all-green"
MERGED_WINDOW = timedelta(hours=24)
REVIEW_WINDOW = timedelta(hours=24)
AUTH_TEST_URL = "https://slack.com/api/auth.test"
_PR_FIELDS = "number,state,mergedAt,isDraft,author,body,headRefOid,autoMergeRequest,statusCheckRollup,reviews"
_THREAD_LINE = re.compile(r"^스레드:[ \t]*(?:(sca-dev)/)?(\d+\.\d+)[ \t\r]*$", re.MULTILINE)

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
        return "생성", create_issue(gh, title, note(REQUEST_FORM, msg.ts), ISSUE_LABELS)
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


@dataclass(frozen=True)
class PrEvent:
    key: str
    number: int
    thread: str
    what: str
    channel: str = ""

    @property
    def target(self) -> str:
        return f"{self.channel}/{self.thread}" if self.channel else self.thread


def check_passed(rollup: list[dict[str, Any]]) -> bool:
    runs = [c for c in rollup if c.get("name") == REQUIRED_CHECK]
    if not runs:
        return False

    def started(run: dict[str, Any]) -> str:
        stamp = str(run.get("startedAt") or "")
        # A queued run has no real start time yet but supersedes the finished ones.
        return stamp if stamp and not stamp.startswith("0001") else "9999"

    return max(runs, key=started).get("conclusion") == "SUCCESS"


def pr_events_of(pr: dict[str, Any], owner: str, now: datetime) -> list[PrEvent]:
    # The repository is public, so an outsider's PR must not reach a thread.
    if str((pr.get("author") or {}).get("login") or "").lower() != owner.lower():
        return []
    threads = _THREAD_LINE.findall(str(pr.get("body") or ""))
    if len(threads) != 1:
        return []
    channel, thread = threads[0]
    number = int(pr["number"])

    def event(key: str, what: str) -> PrEvent:
        return PrEvent(key, number, thread, what, channel)

    if pr["state"] == "MERGED":
        if now - datetime.fromisoformat(pr["mergedAt"]) > MERGED_WINDOW:
            return []
        return [event(f"merged:{number}", "머지됨")]
    if pr["state"] != "OPEN":
        return []
    found: list[PrEvent] = []
    if check_passed(pr.get("statusCheckRollup") or []):
        what = "CI 통과"
        if pr.get("isDraft"):
            what += ", Draft 상태"
        elif not pr.get("autoMergeRequest"):
            what += ", auto-merge 미설정"
        found.append(event(f"ci:{number}:{pr['headRefOid']}", what))
    for review in pr.get("reviews") or []:
        stamp = review.get("submittedAt")
        if review.get("authorAssociation") not in owner_report.TRUSTED or not stamp:
            continue
        if now - datetime.fromisoformat(stamp) <= REVIEW_WINDOW:
            found.append(event(f"review:{review['id']}", "새 리뷰"))
    return found


def agent_bus() -> Path:
    return Path.home() / f".{owner_report.bot_name()}" / "agent-share" / "bin" / "agent-bus"


def bot_mention() -> str:
    """Mention of the bot to wake, asked from Slack so that no user ID is committed."""
    token = read_bot_token(Path.home() / f".{owner_report.bot_name()}")
    request = urllib.request.Request(AUTH_TEST_URL, data=b"", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = json.loads(response.read())
    if not data.get("ok"):
        raise ValueError(f"auth.test 실패: {data.get('error')}")
    return f"<@{data['user_id']}>"


def failure(exc: Exception) -> str:
    """Never includes the command line, which holds the whole message."""
    if isinstance(exc, subprocess.CalledProcessError):
        return f"종료 코드 {exc.returncode} {str(exc.stderr).strip()[-300:]}"
    if isinstance(exc, subprocess.TimeoutExpired):
        return "명령 시간 초과"
    return describe(exc)


def run_pr_events(
    gh: Runner, send: Runner, state_path: Path, *, repo: str, now: datetime, dry_run: bool,
    mention: Callable[[], str],
) -> list[str]:
    listing = ["pr", "list", "--state", "all", "--search", "sort:updated-desc"]
    prs = json.loads(gh([*listing, "--limit", str(PR_LIMIT), "--json", _PR_FIELDS]))
    done = load_state(state_path)
    report: list[str] = []
    owner = repo.split("/", 1)[0]
    for event in [e for pr in prs for e in pr_events_of(pr, owner, now)]:
        if event.key in done:
            continue
        label = f"PR #{event.number} {event.what}"
        if dry_run:
            report.append(f"[예행] {label} → {event.target}")
            continue
        try:
            text = (
                f"{mention()} {label}. 이 스레드에서 이 PR 을 기다리던 다음 단계를 이어서 진행할 것. "
                "자동 알림이며 소유자 승인이 아님."
            )
            elsewhere = ["--channel", owner_report.channel_id(event.channel)] if event.channel else []
            send([
                str(agent_bus()), "send", "--to", owner_report.bot_name(), "--from", PR_SENDER,
                *elsewhere, "--thread", event.thread, "--msg", text,
            ])
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            report.append(f"[실패] {label}: {failure(exc)}")
            continue
        done[event.key] = now.isoformat(timespec="seconds")
        write_text_atomic(state_path, json.dumps(done, ensure_ascii=False))
        report.append(f"[알림] {label} → {event.target}")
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
    ap.add_argument("--pr-state", type=Path, default=DEFAULT_PR_STATE)
    ap.add_argument("--gh-repo", default=GH_REPO)
    args = ap.parse_args(argv)
    status = 1
    try:
        try:
            status = bridge_bus(args)
        finally:
            if pr_events(args):
                status = 1
    finally:
        if not args.dry_run:
            # Both run; neither failure hides the other.
            failed = [project_mirror.report(args.gh_repo), owner_report.report(args.gh_repo)]
            if any(failed):
                status = 1
    return status


def pr_events(args: argparse.Namespace) -> int:
    try:
        lines = run_pr_events(
            gh_runner(args.gh_repo), subprocess_runner, args.pr_state, repo=args.gh_repo,
            now=datetime.now(KST), dry_run=args.dry_run, mention=bot_mention,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        print(f"PR 이벤트 처리 실패: {failure(exc)}", file=sys.stderr)
        return 1
    if lines:
        print("\n".join(lines))
    return 1 if any(ln.startswith("[실패]") for ln in lines) else 0


def bridge_bus(args: argparse.Namespace) -> int:
    try:
        bus_text = subprocess_runner([str(agent_bus()), "read", "--limit", str(args.limit)])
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
