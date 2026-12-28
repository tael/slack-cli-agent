#!/usr/bin/env python3
"""Reads Slack workspaces with the owner's web session (xoxc token plus d cookie).

Usage: slackread.py <workspace> <command> [options]
Commands: auth | channels | history | thread | search | users | link | ask | wait

Everything comes from `$SCA_STATE_DIR/slack-read.json`; without it the script stops with
NOT_CONFIGURED. Shape:

    {"workspaces": {"<name>": {"sessions_file": "/path/slack-sessions.json"}
                            | {"keychain_service": "<service>"}},
     "ask_target": {"workspace": "<name>", "channel": "C...", "name": "...",
                    "bot": "U...", "bot_name": "..."}}

A sessions_file holds {"<name>": {"xoxc": "...", "xoxd": "..."}}. A keychain_service is a
macOS keychain service with accounts xoxc and xoxd. ask_target is optional and is the only
place a message can be written; ask and wait stop with NOT_CONFIGURED without it.
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://slack.com/api/"
CONFIG_NAME = "slack-read.json"
STATE_DIR_ENV = "SCA_STATE_DIR"
NOT_CONFIGURED = "설정 안 됨"
ASK_MAX_LEN = 3000


def config_path():
    state_dir = os.environ.get(STATE_DIR_ENV, "").strip()
    if not state_dir:
        sys.exit(f"{NOT_CONFIGURED} : {STATE_DIR_ENV} 가 없어 {CONFIG_NAME} 위치를 알 수 없음")
    return Path(state_dir) / CONFIG_NAME


def load_config():
    path = config_path()
    if not path.is_file():
        sys.exit(f"{NOT_CONFIGURED} : {path} 가 없음. 이 봇은 슬랙 조회를 쓸 수 없다")
    try:
        cfg = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        sys.exit(f"{NOT_CONFIGURED} : {path} 를 읽지 못함 ({type(exc).__name__})")
    workspaces = cfg.get("workspaces") if isinstance(cfg, dict) else None
    if not isinstance(workspaces, dict) or not workspaces:
        sys.exit(f"{NOT_CONFIGURED} : {path} 에 workspaces 가 없음")
    return cfg


CONFIG: dict = {}


def ask_target():
    target = CONFIG.get("ask_target")
    if not isinstance(target, dict) or not all(target.get(k) for k in ("workspace", "channel", "bot")):
        sys.exit(f"{NOT_CONFIGURED} : ask_target 이 없어 ask·wait 를 쓸 수 없음")
    return {"ws": target["workspace"], "channel": target["channel"], "bot": target["bot"],
            "name": target.get("name") or target["channel"], "bot_name": target.get("bot_name") or target["bot"]}


def creds(ws):
    spec = CONFIG["workspaces"][ws]
    if spec.get("sessions_file"):
        try:
            entry = json.loads(Path(spec["sessions_file"]).read_text("utf-8")).get(ws) or {}
        except (OSError, ValueError) as exc:
            sys.exit("세션 파일을 읽지 못함 : {} ({})".format(spec["sessions_file"], type(exc).__name__))
        if not entry.get("xoxc") or not entry.get("xoxd"):
            sys.exit("세션 파일에 {} 항목 없음 : {}".format(ws, spec["sessions_file"]))
        return [entry["xoxc"].strip(), entry["xoxd"].strip()]
    svc = spec.get("keychain_service")
    if not svc:
        sys.exit(f"{NOT_CONFIGURED} : {ws} 워크스페이스에 sessions_file 도 keychain_service 도 없음")
    out = []
    for acct in ("xoxc", "xoxd"):
        r = subprocess.run(
            ["security", "find-generic-password", "-s", svc, "-a", acct, "-w"],
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            sys.exit(f"키체인 항목 없음 : {svc} / {acct}")
        out.append(r.stdout.strip())
    return out


def call(ws, method, **params):
    xoxc, xoxd = creds(ws)
    body = {k: v for k, v in params.items() if v is not None}
    body["token"] = xoxc
    req = urllib.request.Request(
        API + method,
        data=urllib.parse.urlencode(body).encode(),
        headers={
            "Cookie": "d=" + xoxd,
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "Mozilla/5.0",
        },
    )
    for attempt in range(3):
        try:
            res = json.load(urllib.request.urlopen(req, timeout=40))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(int(e.headers.get("Retry-After", 3)))
                continue
            sys.exit(f"HTTP {e.code} : {method}")
        if not res.get("ok") and res.get("error") == "ratelimited" and attempt < 2:
            time.sleep(3)
            continue
        return res
    return res


def die_if_err(res, method):
    if not res.get("ok"):
        sys.exit("{} 실패 : {}".format(method, res.get("error")))


_user_cache: dict = {}


def user_name(ws, uid):
    if not uid:
        return ""
    if uid not in _user_cache:
        r = call(ws, "users.info", user=uid)
        u = (r.get("user") or {}) if r.get("ok") else {}
        prof = u.get("profile") or {}
        _user_cache[uid] = prof.get("real_name") or u.get("name") or uid
    return _user_cache[uid]


def fmt_ts(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError, OverflowError, OSError):
        return str(ts)


def print_msgs(ws, msgs, names):
    for m in reversed(msgs):
        who = m.get("user_profile", {}).get("real_name") or m.get("username") or ""
        if not who and names:
            who = user_name(ws, m.get("user") or m.get("bot_id"))
        text = (m.get("text") or "").replace("\n", "\n    ")
        extra = ""
        if m.get("reply_count"):
            extra = "  [스레드 {}개]".format(m["reply_count"])
        if m.get("files"):
            extra += f"  [파일 {len(m['files'])}개]"
        print("[{}] {}{}  ts={}".format(fmt_ts(m.get("ts")), who or m.get("user", "?"), extra, m.get("ts")))
        if text:
            print("    " + text)


def resolve_channel(ws, name):
    if name.startswith(("C", "D", "G")) and name.isupper() is False and len(name) >= 9:
        return name
    if len(name) >= 9 and name[0] in "CDG" and name.replace("_", "").isalnum() and name.upper() == name:
        return name
    cur = None
    while True:
        r = call(ws, "users.conversations", types="public_channel,private_channel,mpim,im",
                 limit=1000, exclude_archived="true", cursor=cur)
        die_if_err(r, "users.conversations")
        for c in r.get("channels", []):
            if c.get("name") == name.lstrip("#"):
                return c["id"]
        cur = (r.get("response_metadata") or {}).get("next_cursor")
        if not cur:
            break
    sys.exit(f"채널을 찾지 못함 : {name} (내가 속한 대화 범위에서 조회함)")


def build_parser():
    p = argparse.ArgumentParser()
    p.add_argument("ws", choices=sorted(CONFIG["workspaces"]))
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("auth")

    c = sub.add_parser("channels")
    c.add_argument("--grep", default=None, help="이름 부분 일치 필터")
    c.add_argument("--types", default="public_channel,private_channel,mpim,im")

    h = sub.add_parser("history")
    h.add_argument("channel")
    h.add_argument("--limit", type=int, default=30)
    h.add_argument("--oldest", default=None, help="unix ts 또는 YYYY-MM-DD")
    h.add_argument("--latest", default=None)
    h.add_argument("--names", action="store_true", help="user id 를 이름으로 바꿔 출력(호출 증가)")

    t = sub.add_parser("thread")
    t.add_argument("channel")
    t.add_argument("thread_ts")
    t.add_argument("--names", action="store_true")

    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("--count", type=int, default=20)
    s.add_argument("--sort", default="timestamp", choices=["timestamp", "score"])

    u = sub.add_parser("users")
    u.add_argument("query", help="이름 또는 user id")

    lk = sub.add_parser("link")
    lk.add_argument("url", help="슬랙 퍼머링크. 그 메시지와 스레드를 출력")
    lk.add_argument("--names", action="store_true")

    k = sub.add_parser("ask", help="설정된 ask_target 채널의 봇에게 묻는다(소유자 계정으로 전송)")
    k.add_argument("text", help="질문 본문. 대상 봇 멘션은 자동으로 앞에 붙는다")
    k.add_argument("--thread", default=None, help="이어 물을 스레드 ts. 없으면 새 스레드")
    k.add_argument("--wait", type=int, default=0, help="전송 뒤 답을 기다릴 최대 초. 0 이면 전송만")
    k.add_argument("--quiet", type=int, default=45, help="봇 마지막 답 뒤 이 초 동안 새 답이 없으면 종료")

    w = sub.add_parser("wait", help="ask 로 만든 스레드에서 봇 답을 기다려 출력")
    w.add_argument("thread_ts")
    w.add_argument("--wait", type=int, default=90)
    w.add_argument("--quiet", type=int, default=45)
    w.add_argument("--after", default=None, help="이 ts 이후 봇 답만 대상. 기본은 스레드 시작")

    return p


def to_ts(v):
    if not v:
        return None
    if "-" in v:
        return str(time.mktime(time.strptime(v, "%Y-%m-%d")))
    return v


def cmd_auth(a):
    r = call(a.ws, "auth.test")
    print(json.dumps({k: r.get(k) for k in ("ok", "error", "team", "team_id", "user", "user_id", "url")},
                     ensure_ascii=False, indent=2))


def cmd_channels(a):
    ws = a.ws
    cur, rows = None, []
    while True:
        r = call(ws, "users.conversations", types=a.types, limit=1000,
                 exclude_archived="true", cursor=cur)
        die_if_err(r, "users.conversations")
        rows += r.get("channels", [])
        cur = (r.get("response_metadata") or {}).get("next_cursor")
        if not cur:
            break
    for ch in rows:
        name = ch.get("name") or ("DM:" + user_name(ws, ch.get("user")) if ch.get("is_im") else ch["id"])
        if a.grep and a.grep not in name:
            continue
        kind = "im" if ch.get("is_im") else "mpim" if ch.get("is_mpim") else \
               "private" if ch.get("is_private") else "public"
        print(f"{ch['id']:<12} {kind:<11} {name}")


def cmd_history(a):
    ws = a.ws
    cid = resolve_channel(ws, a.channel)
    r = call(ws, "conversations.history", channel=cid, limit=a.limit,
             oldest=to_ts(a.oldest), latest=to_ts(a.latest))
    die_if_err(r, "conversations.history")
    print(f"# channel={cid}  메시지 {len(r.get('messages', []))}건")
    print_msgs(ws, r.get("messages", []), a.names)


def cmd_thread(a):
    ws = a.ws
    cid = resolve_channel(ws, a.channel)
    r = call(ws, "conversations.replies", channel=cid, ts=a.thread_ts, limit=200)
    die_if_err(r, "conversations.replies")
    msgs = r.get("messages", [])
    print(f"# channel={cid} thread={a.thread_ts}  메시지 {len(msgs)}건")
    print_msgs(ws, list(reversed(msgs)), a.names)


def cmd_search(a):
    r = call(a.ws, "search.messages", query=a.query, count=a.count, sort=a.sort)
    die_if_err(r, "search.messages")
    mm = r.get("messages") or {}
    print(f"# 질의={a.query}  총 {mm.get('total')}건 중 {len(mm.get('matches', []))}건 출력")
    for m in mm.get("matches", []):
        ch = (m.get("channel") or {}).get("name") or (m.get("channel") or {}).get("id")
        print("[{}] #{}  {}".format(fmt_ts(m.get("ts")), ch, m.get("username") or m.get("user")))
        print("    " + (m.get("text") or "").replace("\n", "\n    "))
        print("    " + (m.get("permalink") or ""))


def cmd_users(a):
    ws = a.ws
    if a.query.startswith("U"):
        r = call(ws, "users.info", user=a.query)
        die_if_err(r, "users.info")
        u = r["user"]
        print("{}  {}  {}".format(u["id"], u.get("real_name"), (u.get("profile") or {}).get("title") or ""))
        return
    cur = None
    while True:
        r = call(ws, "users.list", limit=500, cursor=cur)
        die_if_err(r, "users.list")
        for u in r.get("members", []):
            hay = " ".join(filter(None, [u.get("name"), u.get("real_name"),
                                         (u.get("profile") or {}).get("display_name")]))
            if a.query.lower() in hay.lower():
                print(f"{u['id']}  {u.get('name') or '':<20} {u.get('real_name')}")
        cur = (r.get("response_metadata") or {}).get("next_cursor")
        if not cur:
            break


def cmd_link(a):
    ws = a.ws
    u = urllib.parse.urlparse(a.url)
    parts = [x for x in u.path.split("/") if x]
    if len(parts) < 3 or parts[0] != "archives":
        sys.exit(f"퍼머링크 형식이 아님 : {a.url}")
    cid, pts = parts[1], parts[2]
    ts = pts[1:-6] + "." + pts[-6:] if pts.startswith("p") else pts
    q = urllib.parse.parse_qs(u.query)
    root = (q.get("thread_ts") or [ts])[0]
    r = call(ws, "conversations.replies", channel=cid, ts=root, limit=200)
    if not r.get("ok"):
        r = call(ws, "conversations.history", channel=cid, latest=ts, inclusive="true", limit=5)
        die_if_err(r, "conversations.history")
        print("# 스레드 조회 실패, 해당 시점 전후 메시지 출력")
        print_msgs(ws, r.get("messages", []), a.names)
        return
    msgs = r.get("messages", [])
    print(f"# channel={cid} thread={root}  메시지 {len(msgs)}건")
    print_msgs(ws, list(reversed(msgs)), a.names)


def cmd_wait(a):
    target = ask_target()
    if a.ws != target["ws"]:
        sys.exit("wait 는 {} 워크스페이스에서만 쓴다".format(target["ws"]))
    wait_replies(a.ws, target["channel"], a.thread_ts, a.after, a.wait, a.quiet)


def main():
    CONFIG.update(load_config())
    a = build_parser().parse_args()
    COMMANDS[a.cmd](a)


def bot_replies(ws, cid, thread_ts, after):
    target = ask_target()
    r = call(ws, "conversations.replies", channel=cid, ts=thread_ts, limit=200)
    die_if_err(r, "conversations.replies")
    out = []
    for m in r.get("messages", []):
        if m.get("ts") == thread_ts:
            continue
        if m.get("user") == target["bot"] and (not after or float(m["ts"]) > float(after)):
            out.append(m)
    return out


def wait_replies(ws, cid, thread_ts, after, wait, quiet):
    target = ask_target()
    deadline = time.time() + wait
    seen: dict = {}
    last_new = None
    while time.time() < deadline:
        for m in bot_replies(ws, cid, thread_ts, after):
            if seen.get(m["ts"]) != m.get("text"):
                seen[m["ts"]] = m.get("text")
                last_new = time.time()
        if seen and last_new and time.time() - last_new >= quiet:
            break
        time.sleep(5)
    msgs = sorted(bot_replies(ws, cid, thread_ts, after), key=lambda m: float(m["ts"]))
    if not msgs:
        print(f"# {wait}초 안에 {target['bot_name']} 답 없음 thread={thread_ts}")
        print("# 같은 턴에서 다시 기다리지 않는다. 늦은 답은 [[WATCH: ...]] 로 넘겨 thread 명령으로 확인한다")
        return False
    print(f"# {target['bot_name']} 답 {len(msgs)}건 thread={thread_ts}")
    for m in msgs:
        print("[{}] {}  ts={}".format(fmt_ts(m["ts"]), target["bot_name"], m["ts"]))
        print("    " + (m.get("text") or "").replace("\n", "\n    "))
    return True


def do_ask(a):
    t = ask_target()
    if a.ws != t["ws"]:
        sys.exit("ask 는 {} 워크스페이스에서만 쓴다".format(t["ws"]))
    text = a.text.strip()
    mention = "<@{}>".format(t["bot"])
    if not text:
        sys.exit("질문 본문이 비었음")
    if not text.startswith(mention):
        text = mention + " " + text
    if len(text) > ASK_MAX_LEN:
        sys.exit(f"질문이 {ASK_MAX_LEN}자 상한을 넘음 ({len(text)}자)")
    if a.thread:
        chk = call(a.ws, "conversations.replies", channel=t["channel"], ts=a.thread, limit=1)
        die_if_err(chk, "conversations.replies")
    r = call(a.ws, "chat.postMessage", channel=t["channel"], text=text,
             thread_ts=a.thread, unfurl_links="false", unfurl_media="false")
    die_if_err(r, "chat.postMessage")
    ts = r["ts"]
    root = a.thread or ts
    print("# 전송 완료 #{} thread={} ts={}".format(t["name"], root, ts))
    if a.wait > 0:
        wait_replies(a.ws, t["channel"], root, ts, a.wait, a.quiet)


COMMANDS = {
    "auth": cmd_auth, "channels": cmd_channels, "history": cmd_history, "thread": cmd_thread,
    "search": cmd_search, "users": cmd_users, "link": cmd_link, "ask": do_ask, "wait": cmd_wait,
}


if __name__ == "__main__":
    main()
