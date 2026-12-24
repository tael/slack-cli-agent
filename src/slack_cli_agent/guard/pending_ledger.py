"""Pending-item ledger: records what an answer left open per session and replays
it on the next turn.

Rules in the persona did not keep an answer from leaving work open, so the
leftover is carried in state instead: the Stop hook writes what the allowed
answer left open, the UserPromptSubmit hook (prompt_start) puts it in front of
the next turn, and finish_review.ledger_unworked blocks a next turn that ends
without touching it.

Keyed by the engine session id, which a resumed thread keeps. Standard
library only: prompt_start imports this on every prompt.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from collections.abc import Mapping
from pathlib import Path

#: "0" turns the whole ledger chain off for the turn: prompt_start stops injecting
#: the previous answer's open items, finish_hook stops recording them and stops
#: spawning the separate left-items judgment, and finish_review.ledger_unworked
#: has nothing to block on. Unset or anything else keeps it on, so a bot whose
#: profile says nothing is unaffected.
OFF_ENV = "SCA_PENDING_LEDGER"

#: finish_review.VERIFY_NESTED_ENV: the nested verify claude call's prompt gets no ledger.
NESTED_ENVS = ("SCA_VERIFY_NESTED",)
OWNER_TIERS = frozenset({"owner", "owner_trusted"})

TTL_SEC = 24 * 3600
MAX_ITEMS = 8
MAX_ITEM_CHARS = 160

_QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”|\'[^\'\n]*\'|`[^`\n]*`')
_ASK_LINE_RE = re.compile(r"^[ \t]*\[\[ASK\]\][ \t]*$", re.MULTILINE)
_HANDED_RE = re.compile(
    r"(?:정해|결정해|골라|선택해|허용해|승인해|알려)\s?(?:주면|주시면|준다면)[^\n.]{0,30}?"
    r"(?:진행|처리|실행|이어|하겠|할게|함\b|함\.)"
)
_LEFT_RE = re.compile(r"남은\s?(?:일|작업|항목|단계)")
#: A left-over phrase reported as done or absent is not left open.
_LEFT_DONE_RE = re.compile(r"없|처리했|처리함|마쳤|끝냈|끝났|완료|해결했|0\s?[건개]")
_NOT_STARTED_RE = re.compile(
    r"아직\s?(?:시작하지\s?않|안\s?한|하지\s?않은|안\s?돌|못\s?한|손대지\s?않"
    r"|(?:확인|조회|검증|점검)하지\s?않(?!았던)|보지\s?않(?!았던)|돌리지\s?않(?!았던))"
)
#: "leftover only/first" as the object of a present-tense verb: what something does, not what is left.
_LEFT_AS_OBJECT_RE = re.compile(
    r"남은\s?(?:일|작업|항목|단계)(?:만|부터)\s?"
    r"(?:(?:처리|실행|진행)?(?:함|한다|합니다|해,)|(?:처리|하기)(?=\s?\())"
)
#: Marks a line that explains code or a change: a parenthesised PR number, "PR", or a "when ..." clause.
_EXPLAINS_RE = re.compile(r"\(#\d+\)|\bPR\b|[가-힣] 때(?!문)")
#: A lookup the code avoids repeating, in the present tense.
_SKIPS_REPEAT_RE = re.compile(r"(?:다시|중복|재조회)[^\n.]{0,20}?(?:않음|않는다|안\s?함|안\s?한다)")
#: The skipped lookup is of items nobody asked about, which names a rule rather than this answer's work.
_SKIPS_UNASKED_RE = re.compile(r"(?:묻지\s?않은|안\s?물어\s?본)[^\n.:]{0,20}?(?:다시|중복|재조회)")
_OWN_TURN_RE = re.compile(r"이번|아직|직접|지시대로|다음\s?(?:턴|번에)|내일|나중|추후")
_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


def _explains(line: str) -> bool:
    return bool(_EXPLAINS_RE.search(line)) and not _OWN_TURN_RE.search(line)


def _skips_unasked(line: str) -> bool:
    return bool(_SKIPS_UNASKED_RE.search(line)) and not _OWN_TURN_RE.search(line)


def describes_skip(line: str) -> bool:
    """True when `line` says the code skips a repeat lookup, not that this answer skipped one."""
    return bool(_SKIPS_REPEAT_RE.search(line)) and (_explains(line) or _skips_unasked(line))


def left_hit(text: str) -> str | None:
    """The phrase, if `text` leaves work open or hands a reversible decision back."""
    body = _QUOTED.sub("", text or "")
    match = _HANDED_RE.search(body) or _NOT_STARTED_RE.search(body)
    if match:
        return match.group(0)
    for match in _LEFT_RE.finditer(body):
        line_end = body.find("\n", match.end())
        line = body[body.rfind("\n", 0, match.start()) + 1 : len(body) if line_end == -1 else line_end]
        if _LEFT_AS_OBJECT_RE.match(body, match.start()) and _explains(line):
            continue
        end = len(body)
        for stop in (body.find("\n", match.end()), body.find(". ", match.end())):
            if stop != -1:
                end = min(end, stop)
        window = body[match.start():min(end, match.end() + 60)]
        if not _LEFT_DONE_RE.search(window):
            return window.strip()
    return None


def has_ask(text: str) -> bool:
    return bool(_ASK_LINE_RE.search(text or ""))


def extract(answer: str) -> tuple[str, ...]:
    """The lines that left work open, each followed by the bullets under it."""
    lines = (answer or "").splitlines()
    items: list[str] = []
    i = 0
    while i < len(lines) and len(items) < MAX_ITEMS:
        line = lines[i].strip()
        if line and left_hit(line):
            items.append(line[:MAX_ITEM_CHARS])
            j = i + 1
            while j < len(lines) and len(items) < MAX_ITEMS:
                nxt = lines[j]
                if not nxt.strip():
                    if j + 1 < len(lines) and _BULLET_RE.match(lines[j + 1]):
                        j += 1
                        continue
                    break
                if not _BULLET_RE.match(nxt):
                    break
                items.append(_BULLET_RE.sub("", nxt).strip()[:MAX_ITEM_CHARS])
                j += 1
            i = j
            continue
        i += 1
    return tuple(items)


def enabled(env: Mapping[str, str] | None = None) -> bool:
    """Whether this turn carries the ledger chain. Default on."""
    return (env if env is not None else os.environ).get(OFF_ENV, "1").strip() != "0"


def state_dir(payload: Mapping[str, object], env: Mapping[str, str] | None = None) -> Path | None:
    """Same place finish_hook keeps its per-turn counters."""
    env = os.environ if env is None else env
    if env.get("FINISH_HOOK_STATE_DIR"):
        return Path(env["FINISH_HOOK_STATE_DIR"])
    transcript = payload.get("transcript_path")
    if not transcript:
        return None
    try:
        return Path(str(transcript)).resolve().parent
    except OSError:
        return None


def ledger_path(directory: Path, session_id: object) -> Path:
    sid = re.sub(r"[^A-Za-z0-9_-]", "_", str(session_id or "nosession"))
    return directory / f"pending-ledger-{sid}.json"


def read(directory: Path | None, session_id: object, *, now: float | None = None) -> tuple[str, ...]:
    if directory is None:
        return ()
    try:
        data = json.loads(ledger_path(directory, session_id).read_text(encoding="utf-8"))
        written = float(data["t"])
        items = data["items"]
    except (OSError, ValueError, KeyError, TypeError):
        return ()
    if (time.time() if now is None else now) - written > TTL_SEC or not isinstance(items, list):
        return ()
    return tuple(str(x) for x in items)


def write(directory: Path | None, session_id: object, items: tuple[str, ...], *, now: float | None = None) -> None:
    if directory is None:
        return
    path = ledger_path(directory, session_id)
    with contextlib.suppress(OSError):
        if not items:
            path.unlink(missing_ok=True)
            return
        path.write_text(
            json.dumps({"t": time.time() if now is None else now, "items": list(items)}, ensure_ascii=False),
            encoding="utf-8",
        )


def context_text(items: tuple[str, ...]) -> str:
    if not items:
        return ""
    body = "\n".join(f"- {item}" for item in items)
    return (
        f"[미완 항목 {len(items)}건] 직전 답에 남긴 일이다. 이번 메시지가 이 항목과 다른 것을 물으면 "
        "그 질문에 먼저 답한다. 항목이 스레드의 최종 목표에 아직 필요하면 답한 뒤 같은 턴에 이어서 처리하고 "
        "결과를 함께 적는다. 목표와 무관해진 항목만 그 사유와 함께 한 줄로 남긴다. 이번 메시지가 계속, "
        "진행처럼 이 항목을 가리키거나 따로 묻는 것이 없으면 이 항목을 먼저 처리하고 결과로 답한다. "
        "삭제, 외부 발송, 비용, 운영 반영처럼 승인이 필요한 것만 이유와 함께 "
        "남기고 [[ASK]] 를 붙인다. 소유자가 중단이나 보류를 지시했으면 그 사실을 한 줄로 적는다.\n" + body
    )


def prompt_context(payload: Mapping[str, object], env: Mapping[str, str] | None = None) -> str:
    """The previous answer's open items for an owner turn's UserPromptSubmit."""
    environ = env if env is not None else os.environ
    if (environ.get("TURN_TIER") or "").strip() not in OWNER_TIERS or any(environ.get(k) for k in NESTED_ENVS):
        return ""
    if not enabled(environ):
        return ""
    return context_text(read(state_dir(payload, environ), payload.get("session_id")))
