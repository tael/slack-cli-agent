"""Secure input: a button opens a modal, and the submitted value goes to the
keychain instead of the thread.

A password or one-time code typed as a reply stays in the channel history.
A modal submission reaches only the app (Socket Mode `interactive` request),
so the value never becomes a message. The button carries the target name and
an expiry and nothing secret; the value is held in memory just long enough
to hand to `security`, and is never logged, audited or passed on.

Optional: runs only when the profile sets `secure_input` true.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from slack_cli_agent.slack.call_errors import SLACK_CALL_ERRORS

from ..config.settings import RuntimeSettings
from ..core.errors import ConfigError
from ..storage.atomic_file import write_text_atomic
from . import keychain_backend as kb

log = logging.getLogger(__name__)

ACTION_OPEN = "secure_input_open"
ACTION_REVEAL = "secure_reveal_open"
CALLBACK_ID = "secure_input_submit"
REVEAL_CALLBACK_ID = "secure_reveal_close"
REVEAL_BLOCK_ID = "secure_reveal_block"
REVEAL_INPUT_ACTION_ID = "secure_reveal_value"
BLOCK_ID = "secure_input_block"
INPUT_ACTION_ID = "secure_input_value"
KEYCHAIN_ACCOUNT = "value"
#: Leading part of the keychain service name. Pass the bot profile name.
DEFAULT_PREFIX = "slack-cli-agent"
DEFAULT_TTL_SEC = 600

_SECURITY = kb.SECURITY_BIN
_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._+-]{0,127}$")
_VIEWER_RE = re.compile(r"^[UW][A-Z0-9]{2,31}$")
_REVEAL_ID_RE = re.compile(r"^[0-9a-f]{16,64}$")
# Used ids older than this cannot be clicked anyway, so the file stays small.
_STATE_KEEP_SEC = 24 * 3600
# Slack caps: button value 2000, input label 2000, placeholder 150.
_WHAT_MAX = 300
_WHY_MAX = 300
_PLACEHOLDER_MAX = 150
_LABEL_MAX = 100


def require_ready(settings_override: Mapping[str, Any]) -> None:
    """Refuses before any button is posted: feature off, or no keychain backend."""
    if not RuntimeSettings().override(settings_override).secure_input:
        raise ConfigError("이 프로필은 secure_input 이 꺼져 있다")
    kb.require_backend()


def valid_target(target: str) -> bool:
    return bool(_TARGET_RE.match(target))


def valid_account(account: str) -> bool:
    return bool(_ACCOUNT_RE.match(account))


def valid_viewer(viewer: str) -> bool:
    return bool(_VIEWER_RE.match(viewer))


def keychain_service(target: str, prefix: str = DEFAULT_PREFIX) -> str:
    return f"{prefix or DEFAULT_PREFIX}/{target}"


def save_to_keychain(target: str, value: str, prefix: str = DEFAULT_PREFIX) -> None:
    """Stores `value` as the keychain item <prefix>/<target>.

    The value is sent on the stdin of `security -i`, so it is in no process
    argument list (`ps` shows arguments). `-X` (hex) would hide it from the
    shell too, but `find-generic-password -w` then reads it back as hex, so
    the value is quoted instead.
    """
    if not valid_target(target):
        raise ValueError("대상 이름 형식이 맞지 않는다")
    if kb.require_backend() != "security":
        kb.linux_store(keychain_service(target, prefix), KEYCHAIN_ACCOUNT, value)
        return
    quoted = '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    command = (
        f"add-generic-password -s {keychain_service(target, prefix)} -a {KEYCHAIN_ACCOUNT} "
        f"-w {quoted} -U\n"
    )
    done = subprocess.run(
        [_SECURITY, "-i"], input=command, capture_output=True, text=True, timeout=15
    )
    # `security -i` exits 0 even when a command fails and prints "returned N".
    reply = (done.stdout or "") + (done.stderr or "")
    if done.returncode != 0 or "returned" in reply:
        raise RuntimeError("키체인 저장 실패")


def read_from_keychain(
    target: str, prefix: str = DEFAULT_PREFIX, account: str = KEYCHAIN_ACCOUNT
) -> str:
    """Reads <prefix>/<target> back as it was typed.

    `find-generic-password -w` prints data that is not ASCII as hex, and a
    plain value such as "123456" looks the same as hex, so `-w` cannot tell
    them apart. `-g` prints `password: 0x<hex>  "<text>"` for non-ASCII data
    and `password: "<text>"` otherwise; that form is parsed here.
    """
    if not valid_target(target) or not valid_account(account):
        raise ValueError("대상 이름 형식이 맞지 않는다")
    if kb.require_backend() != "security":
        return kb.linux_lookup(keychain_service(target, prefix), account)
    done = subprocess.run(
        [_SECURITY, "find-generic-password", "-s", keychain_service(target, prefix),
         "-a", account, "-g"],
        capture_output=True, text=True, timeout=15,
    )
    if done.returncode != 0:
        raise RuntimeError("키체인 항목을 읽지 못했다")
    for line in (done.stderr or "").splitlines():
        if line.startswith("password: "):
            body = line[len("password: "):]
            if body.startswith("0x"):
                return bytes.fromhex(body[2:].split()[0]).decode("utf-8")
            return body[1:-1] if body.startswith('"') and body.endswith('"') else body
    raise RuntimeError("키체인 항목에 값이 없다")


def delete_from_keychain(
    target: str, prefix: str = DEFAULT_PREFIX, account: str = KEYCHAIN_ACCOUNT
) -> None:
    if not valid_target(target) or not valid_account(account):
        raise ValueError("대상 이름 형식이 맞지 않는다")
    if kb.require_backend() != "security":
        kb.linux_delete(keychain_service(target, prefix), account)
        return
    done = subprocess.run(
        [_SECURITY, "delete-generic-password", "-s", keychain_service(target, prefix),
         "-a", account],
        capture_output=True, text=True, timeout=15,
    )
    if done.returncode != 0:
        raise RuntimeError("키체인 항목을 삭제하지 못했다")


class RevealStore:
    """Records which reveal ids were already opened, so each opens once.

    With no path the record lives in memory only and is lost on restart.
    """

    def __init__(self, path: Path | None = None, now: Callable[[], float] = time.time) -> None:
        self._path = path
        self._now = now
        self._lock = threading.Lock()
        self._memory: dict[str, float] = {}

    def _load(self) -> dict[str, float]:
        if self._path is None:
            return self._memory
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        # An unreadable file must not reopen used ids, so the caller fails closed.
        return {str(k): float(v) for k, v in dict(raw.get("used") or {}).items()}

    def claim(self, reveal_id: str) -> bool:
        """Marks the id used before the modal opens. False when it was used already."""
        with self._lock:
            used = self._load()
            if reveal_id in used:
                return False
            now = self._now()
            used = {k: v for k, v in used.items() if now - v < _STATE_KEEP_SEC}
            used[reveal_id] = now
            if self._path is None:
                self._memory = used
            else:
                write_text_atomic(self._path, json.dumps({"used": used}))
            return True


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass(frozen=True)
class InputContext:
    """What the requested value is and why it is needed."""

    what: str = ""
    why: str = ""
    placeholder: str = ""
    prompt: str = ""


def request_blocks(
    target: str,
    expires_at: float,
    prompt: str = "",
    context: InputContext | None = None,
) -> list[dict[str, Any]]:
    context = context or InputContext()
    what = _clip(context.what, _WHAT_MAX)
    why = _clip(context.why, _WHY_MAX)
    placeholder = _clip(context.placeholder, _PLACEHOLDER_MAX)
    lines = [f"*보안 입력 요청* : `{target}`"]
    if what:
        lines.append(f"입력할 값 : {what}")
    if why:
        lines.append(f"용도 : {why}")
    if prompt:
        lines.append(prompt)
    lines.append("버튼을 누르면 입력창이 열림. 입력 값은 채팅에 남지 않음")
    # The button value stays `target|expires`; context rides after a third `|` as JSON.
    value = f"{target}|{int(expires_at)}"
    if what or why or placeholder:
        extra = {"w": what, "y": why, "p": placeholder}
        value += "|" + json.dumps(extra, ensure_ascii=False, separators=(",", ":"))
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(lines)},
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": ACTION_OPEN,
                    "text": {"type": "plain_text", "text": "입력창 열기"},
                    "style": "primary",
                    "value": value,
                }
            ],
        },
    ]


def reveal_blocks(
    target: str,
    account: str,
    expires_at: float,
    prompt: str = "",
    *,
    viewer: str = "",
    reveal_id: str = "",
    delete_after: bool = False,
) -> list[dict[str, Any]]:
    body = prompt or "버튼을 누르면 창이 열려 값을 복사할 수 있음. 값은 채팅에 남지 않음"
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*값 보기 요청* : `{target}`\n{body}",
            },
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": ACTION_REVEAL,
                    "text": {"type": "plain_text", "text": "값 보기"},
                    "style": "primary",
                    "value": (
                        f"{target}|{account}|{int(expires_at)}|{viewer}|{reveal_id}|"
                        f"{int(delete_after)}"
                    ),
                }
            ],
        },
    ]


def post_reveal(
    client: Any,
    channel: str,
    thread_ts: str,
    target: str,
    *,
    account: str = KEYCHAIN_ACCOUNT,
    now: Callable[[], float] = time.time,
    ttl_sec: int = DEFAULT_TTL_SEC,
    prompt: str = "",
    viewer: str = "",
    delete_after: bool = False,
) -> str:
    """Posts the reveal button for keychain item <profile>/<target> and returns its ts."""
    if not valid_target(target) or not valid_account(account):
        raise ValueError("대상 이름 또는 계정 이름 형식이 맞지 않는다")
    if viewer and not valid_viewer(viewer):
        raise ValueError("열람자 사용자 ID 형식이 맞지 않는다")
    # A channel post would show the button to everyone in it; only a DM keeps it private.
    if not channel.startswith("D"):
        raise ValueError("값 보기 요청은 DM 에만 게시할 수 있다")
    expires_at = now() + ttl_sec
    kwargs: dict[str, Any] = {
        "channel": channel,
        "text": f"값 보기 요청 : {target}",
        "blocks": reveal_blocks(
            target, account, expires_at, prompt,
            viewer=viewer, reveal_id=secrets.token_hex(16), delete_after=delete_after,
        ),
    }
    if thread_ts:
        kwargs["thread_ts"] = thread_ts
    response = client.chat_postMessage(**kwargs)
    return str(response.get("ts") or "")


def post_request(
    client: Any,
    channel: str,
    thread_ts: str,
    target: str,
    *,
    now: Callable[[], float] = time.time,
    ttl_sec: int = DEFAULT_TTL_SEC,
    context: InputContext | None = None,
) -> str:
    """Posts the button message and returns its ts."""
    if not valid_target(target):
        raise ValueError("대상 이름은 영문·숫자·점·밑줄·하이픈 64자 이하")
    context = context or InputContext()
    if not context.what.strip() or not context.why.strip():
        raise ValueError("입력할 값(what)과 용도(why)를 모두 적어야 한다")
    expires_at = now() + ttl_sec
    kwargs: dict[str, Any] = {
        "channel": channel,
        "text": f"보안 입력 요청 : {target} (입력할 값 : {_clip(context.what, _WHAT_MAX)})",
        "blocks": request_blocks(target, expires_at, context.prompt, context),
    }
    if thread_ts:
        kwargs["thread_ts"] = thread_ts
    response = client.chat_postMessage(**kwargs)
    return str(response.get("ts") or "")


class SecureInput:
    def __init__(
        self,
        client: Any,
        owner_user_id: str,
        *,
        save: Callable[[str, str], None] | None = None,
        now: Callable[[], float] = time.time,
        on_saved: Callable[[dict[str, Any]], None] | None = None,
        bot_user_id: Callable[[], str] = lambda: "",
        keychain_prefix: str = DEFAULT_PREFIX,
        reveal_state_path: Path | None = None,
        delete: Callable[[str, str, str], None] = delete_from_keychain,
    ) -> None:
        self._client = client
        self._reveals = RevealStore(reveal_state_path, now)
        self._delete = delete
        self._owner = owner_user_id
        self._prefix = keychain_prefix or DEFAULT_PREFIX
        self._save = save or (lambda t, v: save_to_keychain(t, v, self._prefix))
        self._now = now
        # Called with a synthetic app_mention event (the owner asking the bot
        # to carry on) once a value is saved. Without it the bot stays silent
        # after a submission, because a modal submit is not a message.
        self._on_saved = on_saved
        self._bot_user_id = bot_user_id

    def handle(self, payload: Mapping[str, Any]) -> dict[str, Any] | None:
        """One interactive payload. Returns an ack payload for view_submission
        (validation errors), otherwise None. Never raises, and never logs
        the payload: it carries the submitted value."""
        kind = str(payload.get("type") or "")
        try:
            if kind == "block_actions":
                if any(a.get("action_id") == ACTION_REVEAL for a in payload.get("actions") or []):
                    self._open_reveal(payload)
                else:
                    self._open_modal(payload)
                return None
            if kind == "view_submission":
                if (payload.get("view") or {}).get("callback_id") == REVEAL_CALLBACK_ID:
                    return None
                return self._submit(payload)
        except Exception:
            log.exception("보안 입력 처리 실패 : type=%s", kind)
            if kind == "view_submission":
                return self._error("처리 중 오류가 났음. 다시 시도 필요")
        return None

    def _is_owner(self, payload: Mapping[str, Any]) -> bool:
        user = str((payload.get("user") or {}).get("id") or "")
        return bool(self._owner) and user == self._owner

    def _ephemeral(self, channel: str, user: str, text: str) -> None:
        if channel and user:
            self._client.chat_postEphemeral(channel=channel, user=user, text=text)

    @staticmethod
    def _error(message: str) -> dict[str, Any]:
        return {"response_action": "errors", "errors": {BLOCK_ID: message}}

    def _open_modal(self, payload: Mapping[str, Any]) -> None:
        action = next(
            (a for a in payload.get("actions") or [] if a.get("action_id") == ACTION_OPEN), None
        )
        if action is None:
            return
        # Without a record on the success path, a button press with no response cannot be told apart as a restart gap
        # or a processing failure.
        log.info("보안 입력 버튼 클릭 : value=%s", action.get("value"))
        if not self._is_owner(payload):
            log.info("보안 입력 버튼 : 소유자 아님 user=%s", (payload.get("user") or {}).get("id"))
            return
        target, _, rest = str(action.get("value") or "").partition("|")
        expires, _, extra_raw = rest.partition("|")
        try:
            extra = json.loads(extra_raw) if extra_raw else {}
        except ValueError:
            extra = {}
        if not isinstance(extra, dict):
            extra = {}
        what = _clip(str(extra.get("w") or ""), _WHAT_MAX)
        why = _clip(str(extra.get("y") or ""), _WHY_MAX)
        placeholder = _clip(str(extra.get("p") or ""), _PLACEHOLDER_MAX)
        channel = str((payload.get("channel") or {}).get("id") or "")
        message = payload.get("message") or {}
        user = str((payload.get("user") or {}).get("id") or "")
        if not valid_target(target) or not expires.isdigit() or self._now() > int(expires):
            log.info("보안 입력 버튼 만료 : value=%s", action.get("value"))
            if channel and user:
                self._client.chat_postEphemeral(
                    channel=channel, user=user,
                    text="보안 입력 요청이 만료됐음. 새로 요청 필요",
                )
            return
        meta = {
            "target": target,
            "exp": int(expires),
            "channel": channel,
            "ts": str(message.get("ts") or ""),
            "thread_ts": str(message.get("thread_ts") or message.get("ts") or ""),
        }
        info = [f"대상 : `{target}`"]
        if what:
            info.append(f"입력할 값 : {what}")
        if why:
            info.append(f"용도 : {why}")
        info.append("저장 위치 : 키체인. 입력 중 글자는 화면에 그대로 보임")
        element: dict[str, Any] = {
            "type": "plain_text_input",
            "action_id": INPUT_ACTION_ID,
            "focus_on_load": True,
            "max_length": 3000,
        }
        if placeholder:
            element["placeholder"] = {"type": "plain_text", "text": placeholder}
        self._client.views_open(
            trigger_id=payload.get("trigger_id"),
            view={
                "type": "modal",
                "callback_id": CALLBACK_ID,
                "private_metadata": json.dumps(meta, ensure_ascii=False),
                "title": {"type": "plain_text", "text": "보안 입력"},
                "submit": {"type": "plain_text", "text": "저장"},
                "close": {"type": "plain_text", "text": "취소"},
                "blocks": [
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": "\n".join(info),
                        },
                    },
                    {
                        "type": "input",
                        "block_id": BLOCK_ID,
                        "label": {"type": "plain_text", "text": _clip(what, _LABEL_MAX) or "값"},
                        "element": element,
                    },
                ],
            },
        )
        log.info("보안 입력 모달 열림 : target=%s", target)

    def _open_reveal(self, payload: Mapping[str, Any]) -> None:
        """Shows the stored value in a modal so the owner can copy it. The value
        goes to the modal only: it is never posted, logged or audited."""
        action = next(
            (a for a in payload.get("actions") or [] if a.get("action_id") == ACTION_REVEAL), None
        )
        if action is None:
            return
        log.info("값 보기 버튼 클릭 : value=%s", action.get("value"))
        parts = str(action.get("value") or "").split("|")
        parts += [""] * (6 - len(parts))
        target, account, expires, viewer, reveal_id, delete_flag = parts[:6]
        channel = str((payload.get("channel") or {}).get("id") or "")
        message = payload.get("message") or {}
        user = str((payload.get("user") or {}).get("id") or "")
        # A button without a viewer is owner-only; with one, only that user may open it.
        allowed = (user == viewer) if viewer else self._is_owner(payload)
        if not allowed:
            log.info("값 보기 버튼 : 열람 권한 없음 user=%s", user)
            self._ephemeral(channel, user, "이 값을 볼 권한이 없음")
            return
        if (not valid_target(target) or not valid_account(account)
                or not expires.isdigit() or self._now() > int(expires)):
            log.info("값 보기 버튼 만료 : value=%s", action.get("value"))
            self._ephemeral(channel, user, "값 보기 요청이 만료됐음. 새로 요청 필요")
            return
        # Claim before reading: a delete-after item is gone on the second click.
        if reveal_id and not self._reveals.claim(reveal_id):
            log.info("값 보기 버튼 : 이미 열람됨 user=%s", user)
            self._ephemeral(channel, user, "이미 열람됨")
            return
        value = read_from_keychain(target, self._prefix, account)
        try:
            self._client.views_open(
                trigger_id=payload.get("trigger_id"),
                view={
                    "type": "modal",
                    "callback_id": REVEAL_CALLBACK_ID,
                    "title": {"type": "plain_text", "text": "값 보기"},
                    "submit": {"type": "plain_text", "text": "닫기"},
                    "close": {"type": "plain_text", "text": "취소"},
                    "blocks": [
                        {
                            "type": "section",
                            "text": {
                                "type": "mrkdwn",
                                "text": f"대상 : `{target}`\n칸을 눌러 전체 선택 후 복사. 채팅에는 남지 않음",
                            },
                        },
                        {
                            "type": "input",
                            "block_id": REVEAL_BLOCK_ID,
                            "optional": True,
                            "label": {"type": "plain_text", "text": "값"},
                            "element": {
                                "type": "plain_text_input",
                                "action_id": REVEAL_INPUT_ACTION_ID,
                                "initial_value": value,
                            },
                        },
                    ],
                },
            )
        finally:
            value = ""
        log.info("값 보기 모달 열림 : target=%s", target)
        if delete_flag == "1":
            try:
                self._delete(target, self._prefix, account)
                log.info("값 보기 뒤 키체인 항목 삭제 : target=%s", target)
            except Exception:
                log.exception("값 보기 뒤 키체인 삭제 실패 : target=%s", target)
        ts = str(message.get("ts") or "")
        if channel and ts:
            text = f"값 표시함 : `{target}` (채팅에는 남지 않음)"
            try:
                self._client.chat_update(
                    channel=channel, ts=ts, text=text,
                    blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": text}}],
                )
            except SLACK_CALL_ERRORS:
                log.exception("값 보기 버튼 메시지 갱신 실패 : target=%s", target)

    def _submit(self, payload: Mapping[str, Any]) -> dict[str, Any] | None:
        view = payload.get("view") or {}
        if view.get("callback_id") != CALLBACK_ID:
            return None
        if not self._is_owner(payload):
            return self._error("소유자만 입력할 수 있음")
        try:
            meta = json.loads(str(view.get("private_metadata") or "{}"))
        except ValueError:
            return self._error("요청 정보를 읽지 못했음. 새로 요청 필요")
        target = str(meta.get("target") or "")
        if not valid_target(target) or self._now() > float(meta.get("exp") or 0):
            return self._error("요청이 만료됐음. 새로 요청 필요")
        field = ((view.get("state") or {}).get("values") or {}).get(BLOCK_ID, {})
        value = str((field.get(INPUT_ACTION_ID) or {}).get("value") or "")
        if not value or "\n" in value or "\r" in value:
            return self._error("한 줄 값이 필요함")
        try:
            self._save(target, value)
        except Exception:
            log.exception("보안 입력 저장 실패 : target=%s", target)
            return self._error("키체인 저장에 실패했음")
        finally:
            value = ""
        log.info("보안 입력 저장 : target=%s", target)
        self._notify_saved(meta, target)
        return None

    def _notify_saved(self, meta: Mapping[str, Any], target: str) -> None:
        channel = str(meta.get("channel") or "")
        if not channel:
            return
        text = f"입력 받음 : `{target}` (키체인 {keychain_service(target, self._prefix)})"
        thread_ts = str(meta.get("thread_ts") or "")
        posted_ts = ""
        try:
            # Rewriting the button message to the received state is the notification itself. A new post is made only
            # when the button message could not be rewritten.
            if meta.get("ts"):
                try:
                    self._client.chat_update(
                        channel=channel, ts=meta["ts"], text=text,
                        blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": text}}],
                    )
                    posted_ts = str(meta["ts"])
                except SLACK_CALL_ERRORS:
                    log.exception("보안 입력 버튼 메시지 갱신 실패 : target=%s", target)
            if not posted_ts:
                response = self._client.chat_postMessage(
                    channel=channel, thread_ts=thread_ts or None, text=text
                )
                posted_ts = str(response.get("ts") or "")
        except SLACK_CALL_ERRORS:
            log.exception("보안 입력 완료 알림 실패 : target=%s", target)
        if self._on_saved is not None and posted_ts:
            event = {
                "type": "app_mention",
                "user": self._owner,
                "channel": channel,
                "ts": posted_ts,
                "event_ts": posted_ts,
                "thread_ts": thread_ts or posted_ts,
                "text": (
                    f"<@{self._bot_user_id()}> 보안 입력 `{target}` 저장 완료. "
                    f"키체인 {keychain_service(target, self._prefix)} 값을 확인하고 하던 작업을 이어서 진행. "
                    "값은 출력하지 않음"
                ),
            }
            # Off the socket thread: the submit ack is due within 3 seconds.
            threading.Thread(
                target=self._run_on_saved, args=(event,), name="secure-input-saved", daemon=True
            ).start()

    def _run_on_saved(self, event: dict[str, Any]) -> None:
        try:
            assert self._on_saved is not None
            self._on_saved(event)
        except Exception:
            log.exception("보안 입력 후속 처리 실패")
