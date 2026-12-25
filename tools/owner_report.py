#!/usr/bin/env python3
"""Report GitHub state: blocked issues to the owner's DM; other exceptions, triage results, stalls, three lines
a day and finished epics to the board channel.

    tools/owner_report.py [--dry-run] [--state FILE] [--gh-repo OWNER/NAME]

Called at the end of agent_bus_issue_bridge.py. --dry-run prints every message that would go out,
including the daily one at any hour, and neither sends nor writes state.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from slack_cli_agent.core.timezones import KST
from slack_cli_agent.storage.atomic_file import write_text_atomic

BOT_ENV = "SCA_BOT_NAME"
# Overridden to rehearse the issue tools against a practice repository.
GH_REPO = os.environ.get("SCA_GH_REPO") or "tael/slack-cli-agent"
DEFAULT_STATE = Path("~/.local/state/sca/owner_report.json").expanduser()
# Written by tools/issue_manager.py between its runs; absent on a host without the daemon.
MANAGER_HEARTBEAT = Path("~/.local/state/sca/issue_manager/round.json").expanduser()
NOTIFY_TOOL = Path(__file__).resolve().parent / "notify-owner.py"
STALE_AFTER = timedelta(hours=24)
IDLE_AFTER = timedelta(hours=2)
DAILY_HOUR = 9
BOARD_CHANNEL = "sca-dev"
# Held by one session working on the issue now; tools/issue_claim.py adds and removes it.
WIP_LABEL = "wip"

# The repository is public: only these authors' titles, links, action lines and ETAs are used.
TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
OWNER_ACTION = re.compile(r"^[ \t>*-]*소유자 조치[ \t*]*:[ \t*]*(.*)$", re.MULTILINE)
_ETA = re.compile(r"\bETA[ \t:*]*(\d{1,2}:\d{2}(?:[ \t]*(?:→|->)[ \t]*\d{1,2}:\d{2})*)")

# First line of the comment tools/issue_triage.py leaves on what it looked over; the second is the result.
TRIAGE_MARK = re.compile(
    r"<!-- sca-triage: (?P<sid>[A-Za-z0-9._-]{4,64}) (?P<key>issue|[0-9a-f]{40}) "
    r"(?P<state>open|plan|done|split|ci|hold|moved) -->"
)
_TRIAGE_RESULT = "점검 결과: "
# The comments tools/issue_stall.py leaves when it takes on a stall and once it is over.
_STALL_MARK = re.compile(r"<!-- sca-stall(?:-end)?: [A-Za-z0-9._-]{4,64}(?: [0-9a-f]{12})? -->")
STALL_RESULT = "정지: "
STALL_END_RESULT = "정지 해소: "

_POST = "body createdAt authorAssociation"
_ISSUE = "number title url updatedAt authorAssociation labels(first: 30) { nodes { name } }"

Gh = Callable[[list[str]], str]
Send = Callable[[str], None]
Snapshot = dict[str, Any]
State = dict[str, Any]


def bot_name() -> str:
    """The bot the tools speak as; there is no default, since every bot differs."""
    name = os.environ.get(BOT_ENV, "")
    if not name:
        raise SystemExit(f"봇 이름을 모른다. 환경변수 {BOT_ENV} 에 봇 이름(상태 디렉터리 ~/.<이름> 의 이름)을 준다")
    return name


def channel_id(name: str, bot: str = "") -> str:
    """Looked up in the bot's local channel map so that no channel ID is committed."""
    bot = bot or bot_name()
    data = json.loads((Path.home() / f".{bot}" / "channels.json").read_text(encoding="utf-8"))
    found = [key for key, value in data.items() if isinstance(value, dict) and value.get("name") == name]
    if len(found) != 1:
        raise ValueError(f"channels.json 에서 채널 {name} 을 하나로 정하지 못했다 (일치 {len(found)}건)")
    return str(found[0])


def fetch(gh: Gh, repo: str, closed_since: datetime) -> Snapshot:
    """Everything a run judges, in one GraphQL call unless a list runs past one page."""
    owner, name = repo.split("/", 1)
    since = json.dumps(closed_since.isoformat(timespec="seconds"))
    wanted = {
        "open": ("issues", "states: OPEN", f"{_ISSUE} {_POST} comments(last: 100) {{ nodes {{ {_POST} }} }}"),
        "prs": ("pullRequests", "states: OPEN", "number title url updatedAt body authorAssociation author { login }"),
        "closed": ("issues", f"states: CLOSED, filterBy: {{since: {since}}}", f"{_ISSUE} closedAt stateReason"),
        "epics": ("issues", 'states: CLOSED, labels: ["epic"]', f"{_ISSUE} stateReason"),
    }
    found: Snapshot = {key: [] for key in wanted}
    cursors: dict[str, str | None] = dict.fromkeys(wanted)
    # A search returns the total with the first few, so merged history is never paged through.
    query_text = json.dumps(f"repo:{repo} is:pr is:merged sort:updated-desc merged:>{json.loads(since)}")
    merged = (
        f"merged: search(query: {query_text}, type: ISSUE, first: 3) "
        "{ issueCount nodes { ... on PullRequest { number title url authorAssociation } } }"
    )
    while cursors:
        parts = []
        for key, cursor in cursors.items():
            connection, args, fields = wanted[key]
            after = f", after: {json.dumps(cursor)}" if cursor else ""
            parts.append(
                f"{key}: {connection}(first: 100, {args}{after}) "
                f"{{ pageInfo {{ hasNextPage endCursor }} nodes {{ {fields} }} }}"
            )
        search = "" if "merged" in found else f" {merged}"
        query = f'query {{ repository(owner: "{owner}", name: "{name}") {{ {" ".join(parts)} }}{search} }}'
        response = json.loads(gh(["api", "graphql", "-f", f"query={query}"]))["data"]
        if search:
            found["merged"] = response["merged"]
        data = response["repository"]
        for key in list(cursors):
            found[key] += data[key]["nodes"]
            page = data[key]["pageInfo"]
            if page["hasNextPage"]:
                cursors[key] = page["endCursor"]
            else:
                del cursors[key]
    return found


def clean(text: str, limit: int) -> str:
    """One line, cut, then escaped so it cannot form a Slack mention or link."""
    line = " ".join(text.split())
    if len(line) > limit:
        line = line[: limit - 1] + "…"
    return line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def describe(item: dict[str, Any], limit: int | None, text: str = "", *, head: str = "") -> str:
    """Number, title and link of an item; an untrusted author's title and link are left out."""
    trusted = item.get("authorAssociation") in TRUSTED
    title = clean(item["title"], limit) if trusted and limit else ""
    parts = [head or f"#{item['number']}", title, text, item["url"] if trusted else ""]
    return " ".join(part for part in parts if part)


def labels(item: dict[str, Any]) -> set[str]:
    return {node["name"] for node in item["labels"]["nodes"]}


def when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp).astimezone(KST)


def trusted_posts(issue: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in [issue, *issue["comments"]["nodes"]] if p.get("authorAssociation") in TRUSTED]


def action_line(issue: dict[str, Any]) -> str:
    found = [m.strip() for p in trusted_posts(issue) for m in OWNER_ACTION.findall(p["body"] or "")]
    return next((line for line in reversed(found) if line), "")


def eta_after(value: str, written: datetime) -> datetime | None:
    hour, minute = map(int, value.split(":"))
    if hour > 23 or minute > 59:
        return None
    due = written.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return due if due >= written.replace(second=0, microsecond=0) else due + timedelta(days=1)


def etas(issue: dict[str, Any]) -> list[datetime]:
    """One deadline per post that states one, oldest post first."""
    deadlines: list[datetime] = []
    for post in trusted_posts(issue):
        values = [
            re.split(r"→|->", match)[-1].strip()
            for line in (post["body"] or "").splitlines() if "ETA 오차" not in line
            for match in _ETA.findall(line)
        ]
        due = eta_after(values[-1], when(post["createdAt"])) if values else None
        if due:
            deadlines.append(due)
    return deadlines


def is_stale(item: dict[str, Any], now: datetime) -> bool:
    return now - when(item["updatedAt"]) >= STALE_AFTER


def is_dependabot(pr: dict[str, Any]) -> bool:
    return (pr["author"] or {}).get("login", "").startswith("dependabot")


def linked_numbers(prs: list[dict[str, Any]]) -> set[str]:
    """Issue numbers named by open PRs. Dependabot bodies quote upstream numbers, so they do not count."""
    return {
        number
        for pr in prs if not is_dependabot(pr)
        for number in re.findall(r"#(\d+)", f"{pr['title']}\n{pr['body'] or ''}")
    }


def is_idle(issue: dict[str, Any], linked: set[str], now: datetime) -> bool:
    """Quiet with no open PR, short of stale. Blocked issues are already reported to the owner."""
    return (
        "status:blocked" not in labels(issue)
        and str(issue["number"]) not in linked
        and now - when(issue["updatedAt"]) >= IDLE_AFTER
        and not is_stale(issue, now)
    )


def alerts(snapshot: Snapshot, state: State, now: datetime) -> tuple[list[str], list[str], State]:
    """Unsent owner DM lines and channel lines, and the state entries to record once they are."""
    urgent: list[str] = []
    lines: list[str] = []
    blocked: dict[str, str] = {}
    stale: dict[str, str] = {}
    eta: dict[str, str] = {}
    idle: dict[str, str] = {}
    linked = linked_numbers(snapshot["prs"])
    for issue in snapshot["open"]:
        key, names = str(issue["number"]), labels(issue)
        if "status:blocked" in names:
            action = action_line(issue)
            if state.get("blocked", {}).get(key) != action:
                if action:
                    text = describe(issue, None, clean(action, 200))
                else:
                    text = describe(issue, 80, "조치 문구 미기재")
                urgent.append(f"[조치 필요] {text}")
                blocked[key] = action
        if WIP_LABEL not in names or "epic" in names:
            continue
        if is_stale(issue, now) and state.get("stale", {}).get(key) != issue["updatedAt"]:
            lines.append(f"[정체] {describe(issue, 80, '24시간 이상 갱신 없음')}")
            stale[key] = issue["updatedAt"]
        if is_idle(issue, linked, now) and state.get("idle", {}).get(key) != issue["updatedAt"]:
            lines.append(f"[멈춤 의심] {describe(issue, 80, '2시간 이상 갱신 없음, 열린 PR 없음')}")
            idle[key] = issue["updatedAt"]
        last = etas(issue)[-2:]
        if len(last) == 2 and all(due < now for due in last):
            due = last[-1].isoformat(timespec="minutes")
            if state.get("eta", {}).get(key) != due:
                lines.append(f"[ETA 2회 경과] {describe(issue, 80, f'마지막 ETA {last[-1]:%m-%d %H:%M}')}")
                eta[key] = due
    for pr in snapshot["prs"]:
        key = str(pr["number"])
        if is_dependabot(pr) or "머지 보류" in (pr["body"] or ""):
            continue
        if is_stale(pr, now) and state.get("stale", {}).get(key) != pr["updatedAt"]:
            lines.append(f"[정체] {describe(pr, 80, '24시간 이상 갱신 없음', head=f'PR #{key}')}")
            stale[key] = pr["updatedAt"]
    return urgent, lines, {"blocked": blocked, "stale": stale, "eta": eta, "idle": idle}


def tool_result(body: str) -> tuple[str, str, bool] | None:
    """The tag and text to report from a tool's comment, and whether it is on a pull request."""
    lines = body.splitlines()
    if len(lines) < 2:
        return None
    if mark := TRIAGE_MARK.fullmatch(lines[0]):
        if mark["state"] in ("done", "split") and lines[1].startswith(_TRIAGE_RESULT):
            return "점검", lines[1].removeprefix(_TRIAGE_RESULT), mark["key"] != "issue"
    elif _STALL_MARK.fullmatch(lines[0]):
        for tag, prefix in (("정지", STALL_RESULT), ("정지 해소", STALL_END_RESULT)):
            if lines[1].startswith(prefix):
                return tag, lines[1].removeprefix(prefix), False
    return None


def tool_results(
    gh: Gh, repo: str, snapshot: Snapshot, state: State, now: datetime,
) -> tuple[list[str], State]:
    """One line per finished triage or stall comment. The list covers closed issues and pull requests too."""
    last = state.get("triage", {})
    since = datetime.fromisoformat(last["since"]) if last else now - timedelta(hours=24)
    path = f"repos/{repo}/issues/comments?since={since.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}&per_page=100"
    pages = json.loads(gh(["api", "--paginate", "--slurp", path]))
    known = {i["number"]: i for key in ("closed", "open", "prs") for i in snapshot[key]}
    sent = list(last.get("sent", []))
    lines = []
    for comment in (c for page in pages for c in page):
        if comment["author_association"] not in TRUSTED or comment["id"] in sent:
            continue
        if not (found := tool_result(comment["body"] or "")):
            continue
        tag, text, on_pr = found
        number = int(comment["issue_url"].rsplit("/", 1)[1])
        head = f"PR #{number}" if on_pr else f"#{number}"
        lines.append(f"[{tag}] {describe(known.get(number, {}), 80, clean(text, 200), head=head)}")
        sent.append(comment["id"])
    # An hour of overlap, so a comment written during this call is not missed.
    return lines, {"since": (now - timedelta(hours=1)).isoformat(timespec="seconds"), "sent": sent}


def unblocked_forgotten(snapshot: Snapshot, state: State) -> State:
    """Drops issues no longer blocked, so blocking them again reports again."""
    still = {str(i["number"]) for i in snapshot["open"] if "status:blocked" in labels(i)}
    return {**state, "blocked": {k: v for k, v in state.get("blocked", {}).items() if k in still}}


def finished_epics(snapshot: Snapshot, known: Iterable[int], gh: Gh, repo: str) -> list[dict[str, Any]]:
    done = []
    for epic in snapshot["epics"]:
        if epic["stateReason"] != "COMPLETED" or epic["number"] in known:
            continue
        path = f"repos/{repo}/issues/{epic['number']}/sub_issues?per_page=100"
        subs = json.loads(gh(["api", "--paginate", path]))
        if all(sub["state"] == "closed" for sub in subs):
            done.append(epic)
    return done


def silent_manager(path: Path | None, state: State, now: datetime) -> tuple[list[str], State]:
    """One line per stamp once the daemon stops writing: a renewed claim keeps its issue looking active."""
    if path is None:
        return [], {}
    try:
        at = json.loads(path.read_text(encoding="utf-8"))["at"]
    except FileNotFoundError:
        return [], {}
    if now - when(at) < IDLE_AFTER or state.get("manager", {}).get("at") == at:
        return [], {}
    hours = int(IDLE_AFTER.total_seconds() // 3600)
    line = f"[멈춤 의심] 이슈 매니저가 {hours}시간 이상 회차를 넘기지 못했다 (마지막 {when(at):%m-%d %H:%M})"
    return [line], {"at": at}


def link(item: dict[str, Any]) -> str:
    """Slack link to an item; only the number for an untrusted author."""
    if item.get("authorAssociation") not in TRUSTED:
        return f"#{item['number']}"
    title = clean(item["title"], 40).replace("|", "｜")
    return f"<{item['url']}|#{item['number']} {title}>"


def count_line(label: str, entries: list[str], total: int) -> str:
    line = f"{label} {total}건"
    if not entries:
        return line
    more = f" 외 {total - len(entries)}건" if total > len(entries) else ""
    return f"{line}: {', '.join(entries)}{more}"


def last_eta(issue: dict[str, Any]) -> str:
    found = etas(issue)
    return f"ETA {found[-1]:%H:%M}" if found else "ETA 미기재"


def daily_since(state: State, now: datetime) -> datetime:
    return datetime.fromisoformat(state["daily_at"]) if state.get("daily_at") else now - timedelta(hours=24)


def daily_text(snapshot: Snapshot, since: datetime) -> str:
    closed = sorted(
        (i for i in snapshot["closed"] if i["stateReason"] == "COMPLETED" and when(i["closedAt"]) > since),
        key=lambda i: i["closedAt"], reverse=True,
    )
    merged = snapshot["merged"]
    blocked = [i for i in snapshot["open"] if "status:blocked" in labels(i)]
    working = [i for i in snapshot["open"] if WIP_LABEL in labels(i)]
    done = " · ".join([
        count_line("이슈", [link(i) for i in closed[:3]], len(closed)),
        count_line("PR", [link(p) for p in merged["nodes"]], merged["issueCount"]),
    ])
    needed = [f"{link(i)} → {clean(action_line(i), 200) or '조치 문구 미기재'}" for i in blocked]
    return "\n".join([
        f"끝난 것 {done}",
        count_line("진행 중", [f"{link(i)} ({last_eta(i)})" for i in working], len(working)),
        count_line("탤 님 필요", needed, len(blocked)),
    ])


def daily_due(state: State, now: datetime) -> bool:
    return now.hour >= DAILY_HOUR and state.get("daily_date") != now.date().isoformat()


def load_state(path: Path) -> State | None:
    """None before the first run. A damaged file raises rather than resending everything."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise ValueError(f"상태 파일 형식이 다르다: {path}")
    return data


def run(
    gh: Gh, send_dm: Send, send_channel: Send, state_path: Path, now: datetime, *,
    repo: str = GH_REPO, dry_run: bool = False, heartbeat: Path | None = None,
) -> list[str]:
    """Sends what is due and records only what was sent. Returns the log lines.

    A failed destination does not stop the other; the first failure is raised at the end.
    """
    loaded = load_state(state_path)
    state = loaded or {}
    since = daily_since(state, now)
    snapshot = fetch(gh, repo, since)
    state = unblocked_forgotten(snapshot, state)
    known = list(state.get("epics", []))
    if loaded is None:
        known = [e["number"] for e in snapshot["epics"]]
    finished = finished_epics(snapshot, known, gh, repo)
    urgent, lines, sent = alerts(snapshot, state, now)
    lines += [f"[완료] {describe(e, 80)}" for e in finished]
    state["epics"] = known
    silent, sent["manager"] = silent_manager(heartbeat, state, now)
    lines += silent
    results, sent["triage"] = tool_results(gh, repo, snapshot, state, now)
    lines += results

    if dry_run:
        return [
            "[예행] 즉시 알림 (소유자 DM)", *(urgent or ["(없음)"]),
            f"[예행] 즉시 알림 (#{BOARD_CHANNEL})", *(lines or ["(없음)"]),
            f"[예행] 일일 보고 (#{BOARD_CHANNEL})", daily_text(snapshot, since),
        ]

    def save() -> None:
        write_text_atomic(state_path, json.dumps(state, ensure_ascii=False))

    log: list[str] = []
    failures: list[Exception] = []

    def deliver(send: Send, text: str, label: str) -> bool:
        try:
            send(text)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            failures.append(exc)
            return False
        log.append(f"[보고] {label}")
        return True

    def record(*fields: str) -> None:
        for field in fields:
            state[field] = {**state.get(field, {}), **sent[field]}

    save()
    if urgent and deliver(send_dm, "\n".join(urgent), f"소유자 DM {len(urgent)}건"):
        record("blocked")
        save()
    if lines and deliver(send_channel, "\n".join(lines), f"즉시 알림 {len(lines)}건"):
        record("stale", "eta", "idle", "manager", "triage")
        state["epics"] = known + [e["number"] for e in finished]
        save()
    if daily_due(state, now) and deliver(send_channel, daily_text(snapshot, since), "일일 보고"):
        state["daily_date"] = now.date().isoformat()
        state["daily_at"] = now.isoformat(timespec="seconds")
        save()
    if failures:
        raise failures[0]
    return log


def run_command(cmd: list[str]) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=120).stdout


def gh_command(cmd: list[str]) -> str:
    return run_command(["gh", *cmd])


def send_dm(text: str) -> None:
    run_command([sys.executable, str(NOTIFY_TOOL), "--dm", bot_name(), text])


def send_board(text: str) -> None:
    run_command([sys.executable, str(NOTIFY_TOOL), "--channel", BOARD_CHANNEL, bot_name(), text])


def report(repo: str = GH_REPO, state_path: Path = DEFAULT_STATE, *, dry_run: bool = False) -> int:
    try:
        lines = run(
            gh_command, send_dm, send_board, state_path, datetime.now(KST),
            repo=repo, dry_run=dry_run, heartbeat=MANAGER_HEARTBEAT,
        )
    except subprocess.CalledProcessError as exc:
        # The command line holds the whole message, so only the exit code and stderr are logged.
        print(f"소유자 보고 실패: 종료 코드 {exc.returncode} {str(exc.stderr).strip()[-300:]}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired) as exc:
        detail = "명령 시간 초과" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        print(f"소유자 보고 실패: {detail}", file=sys.stderr)
        return 1
    if lines:
        print("\n".join(lines))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE)
    ap.add_argument("--gh-repo", default=GH_REPO)
    args = ap.parse_args(argv)
    return report(args.gh_repo, args.state, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
