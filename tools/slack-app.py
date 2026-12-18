#!/usr/bin/env python3
"""Manage Slack apps with a configuration token. Only what works without a browser is done here.

Tokens live in ~/.slack-app-config/<workspace>.{access,refresh}. The access token expires in 12 hours; a stored one
younger than 11 hours is reused, otherwise it is rotated (the explicit rotate command always rotates).

    tools/slack-app.py rotate   <ws>     tools/slack-app.py validate <ws> <manifest-file>     tools/slack-app.py
create   <ws> <manifest-file>     tools/slack-app.py get     <ws> <app_id>     tools/slack-app.py icon    <ws>
<app_id> <png-file>     tools/slack-app.py update  <ws> <app_id> <manifest-file>     tools/slack-app.py list    <ws>
tools/slack-app.py diff    <ws> <app_id> <manifest-file>     tools/slack-app.py register <ws> <app_id> <bot-name>
<manifest-file>     tools/slack-app.py audit   [<ws>]     tools/slack-app.py discover <ws> <bot-name> <manifest-file>
tools/slack-app.py restore-name <ws> <app_id>

diff compares the repository source of truth (slack-apps/<name>.json) with the settings actually uploaded to Slack. If
the source is edited and the upload is forgotten, every test passes while the bot runs on the old settings. It is not
part of preflight on the boot path: a Slack outage must not block bot startup. Exit code 1 if there is any difference.

register records the app in the operating registry (~/.slack-app-config/registry.json). audit walks that whole
registry doing the same comparison, and exits 1 if there is any difference or lookup failure, so that the daily
launchd audit has something to read; a diff nobody runs is the same as a value written that nobody reads. With ws,
only that workspace is checked.

discover is for bots whose app ID is unknown. It reads the bot token from the bot's state directory, recovers the app
ID with auth.test and bots.info, and registers it.

Only two things need a browser: approving the workspace install and issuing the app-level token (xapp). The icon is
uploaded with apps.icon.set (square, 512px to 2000px). Everything else is done by this script.

icon and update restore the bot user name at the end. When app settings change, Slack overwrites the bot user record's
real_name with bot_user.display_name (English) and blanks display_name. A non-English name can only be set with
users.profile.set (a bot token gets not_allowed_token_type), and a non-ASCII name in the manifest gives bad_username.
Right after apps.icon.set the real name turns English and mention autocomplete falls back to English. The name to
restore is display_information.name, and the user token is read from
~/.slack-app-config/<ws>.user.json, or from the slack entry (xoxc+xoxd) in ~/.mcp.json.
restore-name runs only that step.

save-manifest <ws> <app_id> <path> [--fallback <file>] stores the exported manifest as the canonical file right after
create. The export is checked (JSON, the four top-level keys, no token or verification pattern) before it is moved into
place. If the export fails, the fallback file is checked the same way and copied with a warning. An existing canonical
file is never overwritten.
"""

from __future__ import annotations

import json
import mimetypes
import re
import secrets
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

# The comparison rules live in the package, so the unit tests and this command run the same code and one side cannot
# be fixed alone.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from slack_cli_agent.slack.app_registry import AppEntry, AppRegistry, audit, read_bot_token
from slack_cli_agent.slack.manifest import AppManifest, ManifestDiff
from slack_cli_agent.storage.atomic_file import write_text_atomic

BASE = Path.home() / ".slack-app-config"
API = "https://slack.com/api/"


def _post(method: str, data: dict[str, str], token: str | None = None) -> dict:
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(API + method, data=body)
    req.add_header("Content-type", "application/x-www-form-urlencoded")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.loads(res.read().decode())


def multipart_body(fields: dict[str, str], file_field: str, path: Path) -> tuple[bytes, str]:
    """Build a multipart/form-data body. Line breaks must be CRLF."""
    boundary = secrets.token_hex(16)
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode()
        )
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}";'
        f' filename="{path.name}"\r\nContent-Type: {mime}\r\n\r\n'.encode()
    )
    parts.append(path.read_bytes())
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _post_file(method: str, fields: dict[str, str], path: Path, token: str) -> dict:
    body, content_type = multipart_body(fields, "file", path)
    req = urllib.request.Request(API + method, data=body)
    req.add_header("Content-type", content_type)
    req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=60) as res:
        return json.loads(res.read().decode())


# Slack config tokens expire 12 hours after generation
# (https://docs.slack.dev/app-manifests/configuring-apps-with-app-manifests); reuse for 11 hours to keep a margin.
ACCESS_REUSE_SECONDS = 11 * 3600
INVALID_REFRESH_MESSAGE = (
    "Orca 가 토큰을 갱신해 로컬 refresh 가 무효 — api.slack.com/apps 에서 새 토큰 발급 후 "
    "~/.slack-app-config/{ws}.refresh 갱신 필요"
)
ROTATED_NOTICE = "토큰을 갱신했다. Orca 쪽 설정 토큰이 무효가 됐을 수 있음(Orca Slack 재연결 필요)"


def rotate(ws: str) -> str:
    """Rotates and stores both tokens. Slack invalidates the old refresh
    token on each rotation, so the new one must be written back. The same
    tael config token is shared with Orca, so a rotation here can invalidate
    Orca's copy; say so on stderr."""
    refresh = (BASE / f"{ws}.refresh").read_text().strip()
    out = _post("tooling.tokens.rotate", {"refresh_token": refresh})
    if not out.get("ok"):
        if out.get("error") in ("invalid_refresh_token", "invalid_refresh"):
            raise SystemExit(f"토큰 갱신 실패: {INVALID_REFRESH_MESSAGE.format(ws=ws)}")
        raise SystemExit(f"토큰 갱신 실패: {out.get('error')}")
    write_text_atomic(BASE / f"{ws}.access", out["token"])
    write_text_atomic(BASE / f"{ws}.refresh", out["refresh_token"])
    print(ROTATED_NOTICE, file=sys.stderr)
    return out["token"]


def access_token(ws: str, now: Callable[[], float] = time.time) -> str:
    """The stored access token while it is younger than ACCESS_REUSE_SECONDS (issue time is the file mtime that
    rotate writes); otherwise rotate. Avoids invalidating a refresh token another app shares."""
    path = BASE / f"{ws}.access"
    if path.is_file():
        age = now() - path.stat().st_mtime
        token = path.read_text().strip()
        if token and 0 <= age < ACCESS_REUSE_SECONDS:
            return token
    return rotate(ws)


def _fail(out: dict) -> None:
    errors = out.get("errors")
    detail = json.dumps(errors, ensure_ascii=False) if errors else out.get("error")
    raise SystemExit(f"실패: {detail}")


MISSING_MANIFEST = "정본 파일 없음"


def _require_manifest(ws: str, app_id: str, manifest: Path) -> Path:
    """Refuse a registry entry whose canonical file is absent; audit would fail on it the next day."""
    path = manifest.resolve()
    if not path.is_file():
        raise SystemExit(
            f"{MISSING_MANIFEST}: {path} — `get {ws} {app_id} > {path}` 로 먼저 저장"
        )
    return path


MANIFEST_KEYS = ("display_information", "features", "oauth_config", "settings")
SECRET_PATTERN = re.compile(r"xox[baprs]-|xapp-|verification")


def _checked_manifest_text(text: str) -> str:
    """Return the text if it is a manifest object with the four top-level keys and no secret pattern."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise SystemExit(f"정본 저장 거부: JSON 이 아니다 ({exc})") from exc
    missing = [k for k in MANIFEST_KEYS if not isinstance(data, dict) or k not in data]
    if missing:
        raise SystemExit(f"정본 저장 거부: 최상위 키 없음 {missing}")
    if SECRET_PATTERN.search(text):
        raise SystemExit("정본 저장 거부: 비밀값 패턴이 들어 있다")
    return text


def _export_text(ws: str, app_id: str) -> str:
    out = _post("apps.manifest.export", {"app_id": app_id}, access_token(ws))
    if not out.get("ok"):
        raise RuntimeError(str(out.get("error")))
    return json.dumps(out["manifest"], ensure_ascii=False, indent=2) + "\n"


def save_manifest(ws: str, app_id: str, dest: Path, fallback: Path | None = None, fetch=_export_text) -> str:
    """Store the canonical manifest at dest. Never overwrites; falls back to a local file when export fails."""
    dest = dest.resolve()
    if dest.exists():
        return f"경고: 정본이 이미 있어 덮어쓰지 않았다: {dest}"
    note = f"정본 저장: {dest}"
    try:
        text = fetch(ws, app_id)
    except (Exception, SystemExit) as exc:  # any export or token failure leads to the fallback
        if fallback is None or not fallback.is_file():
            raise SystemExit(f"get 실패({exc})이고 폴백 파일도 없다") from exc
        text = fallback.read_text(encoding="utf-8")
        note = f"경고: get 실패({exc}). 폴백 {fallback} 를 정본으로 저장했다: {dest}"
    _checked_manifest_text(text)
    write_text_atomic(dest, text, mode=0o644)
    return note


def _differences(ws: str, app_id: str, manifest: Path) -> list[str]:
    if not manifest.is_file():
        raise FileNotFoundError(f"{MISSING_MANIFEST}: {manifest}")
    out = _post("apps.manifest.export", {"app_id": app_id}, access_token(ws))
    if not out.get("ok"):
        raise RuntimeError(str(out.get("error")))
    return list(ManifestDiff().differences(AppManifest.from_path(manifest), AppManifest(out["manifest"])))


def _audit(only_workspace: str = "") -> None:
    entries = [
        entry for entry in AppRegistry().entries()
        if not only_workspace or entry.workspace == only_workspace
    ]
    if not entries:
        registry = AppRegistry()
        if registry.is_configured():
            # A file with zero entries is an incident, not an absence. Exiting 0 would let the daily audit pass
            # looking like all clear.
            print(f"레지스트리에 읽을 항목이 없다 : {registry.path}")
            raise SystemExit(1)
        print("레지스트리에 등록된 앱이 없다. register 로 먼저 적는다")
        raise SystemExit(0)
    findings = audit(entries, lambda e: _differences(e.workspace, e.app_id, e.manifest))
    for finding in findings:
        if finding.error.startswith(MISSING_MANIFEST):
            print(f"{finding.name}: {finding.error}")
            continue
        if finding.error:
            print(f"{finding.name}: 조회 실패 - {finding.error}")
            continue
        print(f"{finding.name}: 차이 {len(finding.differences)}건")
        for line in finding.differences:
            print(f"  {line}")
    print(f"앱 {len(entries)}개 중 이상 {len(findings)}건")
    raise SystemExit(1 if findings else 0)


def _get(method: str, params: dict[str, str], token: str) -> dict:
    url = API + method + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.loads(res.read().decode())


def _app_id_of(name: str) -> str:
    """Recover the app ID with the running bot's own token. auth.test returns only bot_id, so bots.info is called once
    more.
    """
    token = read_bot_token(Path.home() / f".{name}")
    if not token:
        raise SystemExit(f"{name} 의 봇 토큰을 찾지 못했다: ~/.{name}")
    who = _get("auth.test", {}, token)
    if not who.get("ok"):
        raise SystemExit(f"auth.test 실패: {who.get('error')}")
    info = _get("bots.info", {"bot": str(who.get("bot_id", ""))}, token)
    if not info.get("ok"):
        raise SystemExit(f"bots.info 실패: {info.get('error')}")
    return str((info.get("bot") or {}).get("app_id", ""))


def bot_user_of(members: list[dict], app_id: str) -> dict | None:
    for member in members:
        profile = member.get("profile") or {}
        if member.get("is_bot") and not member.get("deleted") and profile.get("api_app_id") == app_id:
            return member
    return None


def needs_name_restore(member: dict, name: str) -> bool:
    profile = member.get("profile") or {}
    return bool(name) and (profile.get("real_name") != name or profile.get("display_name") != name)


def _user_session(ws: str = "") -> tuple[str, str]:
    """User session (xoxc+xoxd) for the workspace. ~/.mcp.json only holds one workspace, so a per-workspace
    file takes precedence: ~/.slack-app-config/<ws>.user.json with keys xoxc and xoxd."""
    per_ws = BASE / f"{ws}.user.json"
    if ws and per_ws.exists():
        saved = json.loads(per_ws.read_text())
        return saved["xoxc"], saved["xoxd"]
    env = json.loads((Path.home() / ".mcp.json").read_text())["mcpServers"]["slack"]["env"]
    return env["SLACK_MCP_XOXC_TOKEN"], env["SLACK_MCP_XOXD_TOKEN"]


def _user_call(method: str, data: dict[str, str], session: tuple[str, str]) -> dict:
    xoxc, xoxd = session
    cookie = xoxd if xoxd.startswith("d=") else f"d={xoxd}"
    req = urllib.request.Request(API + method, data=urllib.parse.urlencode(data).encode())
    req.add_header("Content-type", "application/x-www-form-urlencoded")
    req.add_header("Authorization", f"Bearer {xoxc}")
    req.add_header("Cookie", cookie)
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.loads(res.read().decode())


def restore_bot_name(app_id: str, token: str, ws: str = "") -> str:
    """After an app settings change, restore the bot user real name and display name to the app name (non-English)."""
    exported = _post("apps.manifest.export", {"app_id": app_id}, token)
    if not exported.get("ok"):
        return f"이름 복구 실패: manifest 조회 {exported.get('error')}"
    name = str((exported["manifest"].get("display_information") or {}).get("name", ""))
    if not name or name.isascii():
        return "이름 복구 대상 아님: 앱 이름이 영문"
    session = _user_session(ws)
    cursor, member = "", None
    while member is None:
        page = _user_call("users.list", {"limit": "500", "cursor": cursor}, session)
        if not page.get("ok"):
            return f"이름 복구 실패: users.list {page.get('error')}"
        member = bot_user_of(page.get("members", []), app_id)
        cursor = (page.get("response_metadata") or {}).get("next_cursor", "")
        if not cursor:
            break
    if member is None:
        return f"이름 복구 실패: {app_id} 의 봇 사용자를 찾지 못함"
    if not needs_name_restore(member, name):
        return f"봇 이름 {name} 그대로임"
    profile = json.dumps({"real_name": name, "display_name": name}, ensure_ascii=False)
    out = _user_call("users.profile.set", {"user": member["id"], "profile": profile}, session)
    if not out.get("ok"):
        return f"이름 복구 실패: users.profile.set {out.get('error')}"
    return f"봇 이름을 {name} 로 되살림 ({member['id']})"


REGISTRY_COMMANDS = ("discover", "register", "save-manifest")


def _registry_command(cmd: str, ws: str, rest: list[str]) -> str:
    """Commands that touch only the local canonical files and the registry, never a Slack write."""
    if cmd == "save-manifest":
        fallback = Path(rest[rest.index("--fallback") + 1]) if "--fallback" in rest else None
        return save_manifest(ws, rest[0], Path(rest[1]), fallback)
    if cmd == "discover":
        app_id = _app_id_of(rest[0])
        manifest = _require_manifest(ws, app_id, Path(rest[1]))
        AppRegistry().register(AppEntry(rest[0], ws, app_id, manifest))
        return f"{rest[0]} app_id={app_id} 를 레지스트리에 적었다"
    manifest = _require_manifest(ws, rest[0], Path(rest[2]))
    AppRegistry().register(AppEntry(rest[1], ws, rest[0], manifest))
    return f"{rest[1]} 를 레지스트리에 적었다"


def main(argv: list[str]) -> None:
    if len(argv) >= 2 and argv[1] == "audit":
        _audit(argv[2] if len(argv) > 2 else "")
        return
    if len(argv) < 3:
        print(__doc__)
        raise SystemExit(2)
    cmd, ws = argv[1], argv[2]

    if cmd in REGISTRY_COMMANDS:
        print(_registry_command(cmd, ws, argv[3:]))
        return
    if cmd == "rotate":
        print(rotate(ws)[:12] + "…  갱신했다")
        return

    token = access_token(ws)
    if cmd == "list":
        out = _post("apps.manifest.export", {"app_id": argv[3]}, token) if len(argv) > 3 else None
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    if cmd == "validate":
        manifest = Path(argv[3]).read_text(encoding="utf-8")
        out = _post("apps.manifest.validate", {"manifest": manifest}, token)
        if not out.get("ok"):
            _fail(out)
        print("매니페스트 이상 없다")
        return
    if cmd == "create":
        manifest = Path(argv[3]).read_text(encoding="utf-8")
        out = _post("apps.manifest.create", {"manifest": manifest}, token)
        if not out.get("ok"):
            _fail(out)
        print(out["app_id"])
        return
    if cmd == "get":
        out = _post("apps.manifest.export", {"app_id": argv[3]}, token)
        if not out.get("ok"):
            _fail(out)
        print(json.dumps(out["manifest"], ensure_ascii=False, indent=2))
        return
    if cmd == "icon":
        out = _post_file("apps.icon.set", {"app_id": argv[3]}, Path(argv[4]), token)
        if not out.get("ok"):
            _fail(out)
        print("아이콘을 올렸다")
        print(restore_bot_name(argv[3], token, ws))
        return
    if cmd == "restore-name":
        print(restore_bot_name(argv[3], token, ws))
        return
    if cmd == "diff":
        out = _post("apps.manifest.export", {"app_id": argv[3]}, token)
        if not out.get("ok"):
            _fail(out)
        local = AppManifest.from_path(Path(argv[4]))
        diffs = ManifestDiff().differences(local, AppManifest(out["manifest"]))
        for line in diffs:
            print(line)
        print("정본과 같다" if not diffs else f"차이 {len(diffs)}건")
        raise SystemExit(1 if diffs else 0)
    if cmd == "update":
        manifest = Path(argv[4]).read_text(encoding="utf-8")
        out = _post("apps.manifest.update", {"app_id": argv[3], "manifest": manifest}, token)
        if not out.get("ok"):
            _fail(out)
        print("갱신했다")
        print(restore_bot_name(argv[3], token, ws))
        # Confirm the applied result here. A successful update only means the request was accepted; Slack returns ok
        # even when it drops some keys.
        diffs = ManifestDiff().differences(
            AppManifest.from_path(Path(argv[4])),
            AppManifest(_post("apps.manifest.export", {"app_id": argv[3]}, token)["manifest"]),
        )
        for line in diffs:
            print(f"  반영 안 됨: {line}")
        if diffs:
            raise SystemExit(1)
        print("정본과 같다")
        return
    raise SystemExit(f"모르는 명령: {cmd}")


if __name__ == "__main__":
    main(sys.argv)
