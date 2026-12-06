"""Stop-hook judgments that catch a turn ending without doing the work.

The *common* judgments as an engine built-in, so a bot built from this repo
gets end-of-turn review with zero profile config:

- gave_up: said a lookup failed and never tried it again
- not_opened: said it skipped opening something it could have opened
- absence_unopened: told "it's ready now" and answered "nothing's there"
  without opening a single thing this turn
- offer: ended by offering to do the next step instead of doing it
- handoff: handed a request to someone else without a real permission wall
- denied_unretried: a tool denial that was never retried another way
- advisor_skipped: gave a decision in an advisor channel without calling
  the advisor this turn
- verify: flags fact sentences the turn's own tool results don't support

Domain-specific judgments are deliberately left out. They don't generalize
past one organization's systems, so they belong in a profile plugin that
calls ``registry.register(name, check, guidance)`` on `default_registry`
(or builds its own `JudgmentRegistry`).

Every judgment is a plain function over `Turn`/`ToolCall` value objects,
not a transcript parser — building a `Turn` from a real Claude Code
transcript (JSONL rows read from the Stop hook's `transcript_path`) is a
separate, thin step (`turn_from_transcript_rows`) so the judgments
themselves are trivial to unit test without a transcript file on disk.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from slack_cli_agent.core.markers import ASK_TAG, strip_control_tags
from slack_cli_agent.guard import pending_ledger as _ledger
from slack_cli_agent.guard.plan_start import ONE_SHOT_JUDGE_ENV, result_event
from slack_cli_agent.guard.pretool.plan_gate import intake_view

HOOK_SCRIPT = Path(__file__).resolve()

#: Claude Code re-injects a blocked Stop hook's own `reason` text as a
#: synthetic user turn prefixed with this string. Without skipping it,
#: every block would look like a fresh human message and reset turn
#: boundaries / block counting on every single block.
STOP_HOOK_FEEDBACK_PREFIX = "Stop hook feedback"

_TAG_LINE = re.compile(r"^\s*\[\[[^\]]*\]\]\s*$")
#: Quoted spans are usually a reply *naming* a forbidden phrase ("the banned
#: line was X"), not using it — judgments strip these out first.
_QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”|\'[^\'\n]*\'')


@dataclass(frozen=True)
class ToolCall:
    """One tool_use this turn, paired with its tool_result text if the
    transcript had one (empty string if the call is still pending)."""

    name: str
    input: Mapping[str, object] = field(default_factory=dict)
    result: str = ""


@dataclass(frozen=True)
class Turn:
    """The observable facts about one turn a judgment needs.

    Fields a given judgment doesn't need are left at their default, the
    same shape guard/base.py's GuardContext uses.
    """

    answer: str
    #: The text the person asked this turn.
    user_prompt: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    #: False for a transcript-less turn (e.g. a DM notice sent with
    #: --no-session-persistence). Judging a turn with no evidence to read
    #: would block every reply, including ones that actually did the work.
    has_transcript: bool = True
    #: Whether the channel this turn posts to requires an advisor call
    #: before a decision ships. Channel configuration isn't this module's
    #: concern — the caller resolves it and passes the answer in.
    is_advisor_channel: bool = False
    #: Substring of the advisor's model name, from ADVISOR_MODEL. Empty uses
    #: advisor_skipped's default hint.
    advisor_model_hint: str = ""
    #: Whether this channel requires a code lookup before a doc-based answer
    #: ships. Resolved by the caller from channel config.
    is_code_first_channel: bool = False
    #: True only for the configured owner's own turn. Authorization carried
    #: by another user must never unlock an external write.
    is_owner_turn: bool = False
    #: The knowledge-file text this turn's system prompt actually carried,
    #: handed over by the engine through KNOWLEDGE_FILE_ENV. Only `verify`
    #: reads it: a code table or mapping the bot answered from is in the
    #: prompt, not in any tool result.
    knowledge: str = ""
    #: TURN_TIER owner_trusted: the owner's DM or a full_authority channel.
    is_full_authority: bool = False
    #: What the previous allowed answer in this session left open
    #: (guard/pending_ledger). Only `ledger_unworked` reads it.
    pending_ledger: tuple[str, ...] = ()


@dataclass(frozen=True)
class Finding:
    name: str
    detail: str
    guidance: str


def _message_text(entry: Mapping[str, object]) -> str:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            block.get("text", "")
            for block in content
            if isinstance(block, Mapping) and block.get("type") == "text"
        )
    return ""


def rows_since_last_human_input(rows: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
    """Rows from (and including) the last real human text input onward.

    A Stop hook's own previous block feedback is also recorded as a `user`
    row (see `STOP_HOOK_FEEDBACK_PREFIX`) and is skipped so it doesn't look
    like a new turn boundary.
    """
    start = 0
    for i, entry in enumerate(rows):
        message = entry.get("message")
        content = message.get("content") if isinstance(message, Mapping) else None
        is_text_user_row = entry.get("type") == "user" and (
            isinstance(content, str)
            or (
                isinstance(content, list)
                and any(isinstance(block, Mapping) and block.get("type") == "text" for block in content)
            )
        )
        if not is_text_user_row:
            continue
        if _message_text(entry).lstrip().startswith(STOP_HOOK_FEEDBACK_PREFIX):
            continue
        start = i
    return list(rows[start:])


def _last_assistant_text(rows: Sequence[Mapping[str, object]]) -> str:
    for entry in reversed(rows):
        message = entry.get("message")
        if not isinstance(message, Mapping) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in reversed(content):
            if isinstance(block, Mapping) and block.get("type") == "text" and (block.get("text") or "").strip():
                return str(block["text"])
    return ""


def _tool_calls_in(rows: Sequence[Mapping[str, object]]) -> tuple[ToolCall, ...]:
    calls: list[ToolCall] = []
    index_by_id: dict[object, int] = {}
    for entry in rows:
        message = entry.get("message")
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, Mapping):
                continue
            if block.get("type") == "tool_use":
                calls.append(ToolCall(name=str(block.get("name") or ""), input=block.get("input") or {}))
                index_by_id[block.get("id")] = len(calls) - 1
            elif block.get("type") == "tool_result":
                idx = index_by_id.get(block.get("tool_use_id"))
                if idx is None:
                    continue
                body = block.get("content")
                if isinstance(body, list):
                    body = " ".join(part.get("text", "") for part in body if isinstance(part, Mapping))
                calls[idx] = replace(calls[idx], result=str(body or ""))
    return tuple(calls)


def turn_from_transcript_rows(
    rows: Sequence[Mapping[str, object]],
    *,
    last_assistant_message: str | None = None,
    user_prompt: str = "",
    is_advisor_channel: bool = False,
    advisor_model_hint: str = "",
    is_code_first_channel: bool = False,
    is_owner_turn: bool = False,
) -> Turn:
    """Builds a `Turn` from raw Claude Code transcript JSONL rows.

    `last_assistant_message` takes priority when the hook payload already
    carries one (Claude Code's Stop event provides it); otherwise this
    falls back to scanning the transcript itself.
    """
    this_turn = rows_since_last_human_input(rows)
    answer = last_assistant_message if last_assistant_message is not None else _last_assistant_text(this_turn)
    if not user_prompt:
        user_prompt = next(
            (
                _message_text(entry)
                for entry in this_turn
                if entry.get("type") == "user"
                and not _message_text(entry).lstrip().startswith(STOP_HOOK_FEEDBACK_PREFIX)
            ),
            "",
        )
    return Turn(
        answer=answer or "",
        user_prompt=user_prompt,
        tool_calls=_tool_calls_in(this_turn),
        has_transcript=bool(rows),
        is_advisor_channel=is_advisor_channel,
        advisor_model_hint=advisor_model_hint,
        is_code_first_channel=is_code_first_channel,
        is_owner_turn=is_owner_turn,
    )


def _input_blob(input_mapping: Mapping[str, object]) -> str:
    try:
        return json.dumps(input_mapping, ensure_ascii=False)
    except TypeError:
        return str(input_mapping)


_OFFER_RE = re.compile(
    r"(원하시면|원하면|필요하시면|필요하면|궁금하면|궁금하시면|말씀 주시면|말씀해 주시면|알려주시면|알려주면)[^\n]*?"
    r"(볼게요|드릴게요|할게요|하겠습니다|드리겠습니다|보겠습니다|이어서|확인해|조사해|파볼"
    r"|말씀해\s*주세요|말씀\s*주세요|답함|답하겠|조회함|조회해|확인함|알려드림|정리함)"
    r"|(더|이어서|추가로|바로)[^\n]{0,20}?(확인|조사|살펴|파|찾아|조회)\S*\s*(볼까요|드릴까요|할까요)"
    r"|(돌려|집계해|확인해|조회해|찾아|살펴|분석해|대조해|재\s?볼|모으면|모아\s?보면)"
    r"[^\n]{0,6}?(볼\s?수\s?있어요|볼\s?수\s?있습니다|잴\s?수도\s?있어요|잴\s?수\s?있어요"
    # 명사형 요약체 답("~볼 수 있음")도 같은 제안형 마무리로 본다
    r"|볼\s?수\s?있음|잴\s?수\s?있음)"
    # 승인 요청형과 이월형 마무리를 같은 제안형으로 본다
    r"|(진행|반영|적용|시작|수정|처리)\s?(해도|할지|할까)[^\n]{0,15}(확인\s?필요|여부|말씀|알려|물어)"
    r"|다음\s?(턴|번)에\s?(이어서|진행|처리|마저)"
)


def offer(turn: Turn) -> str | None:
    """The offending line, if the answer's last two lines hand the next,
    reversible step to a human instead of taking it. `[[ASK]]` means this
    is a deliberate approval wait, not an offer, so it's exempt."""
    answer = turn.answer
    if not answer or ASK_TAG in answer:
        return None
    lines = [line for line in answer.splitlines() if line.strip() and not _TAG_LINE.match(line)]
    for line in lines[-2:]:
        if _OFFER_RE.search(_QUOTED.sub("", line)):
            return line.strip()
    return None


#: Work that waits for a person: deletion, an external send, cost, a production
#: change, or an explicit approval step such as a final submit button.
_APPROVAL_WORK_RE = re.compile(
    r"삭제|지우|지울|제거|폐기|drop\b|truncate|발송|전송|보내|보낼|메일|문자|공지|게시|결제|구매|주문|비용|과금|유료|요금"
    r"|운영|프로덕션|production|prod\b|배포|재기동|재시작|머지|merge|해지|환불|송금|이체|승인|finish|버튼|제출"
    r"|되돌릴\s?수\s?없|되돌리기\s?어려|복구하기\s?어려|비가역",
    re.IGNORECASE,
)
#: The act itself, not a mention: "배포 상태" names a thing to look up, "배포 뒤"
#: and "메일을 보내" name work that waits for approval.
_APPROVAL_ACT_RE = re.compile(
    r"(?:삭제|제거|폐기|발송|전송|결제|구매|주문|배포|재기동|재시작|머지|해지|환불|송금|이체|제출|게시|과금)"
    r"(?:을|를)?\s?(?:하|해|한|할|시|뒤|후|전|승인|대기)"
    r"|보내|보낼|지우|지울|승인|버튼|finish|비용이\s?(?:발생|들)|운영\s?(?:반영|변경|적용)",
    re.IGNORECASE,
)
_READ_ASK_RE = re.compile(
    r"(?:확인|조회|조사|살펴|찾아|알아|점검|검토|분석|대조|열어|읽어|들여다)\S{0,4}\s?"
    r"(?:볼까요|드릴까요|할까요|봐도\s?될까요)"
)
_CHECK_NEEDED_RE = re.compile(r"(?:확인|조회|검증|점검)(?:이|가)?\s?필요(?:합니다|해요|함|하다)")
_CHECK_NEEDED_BY_OTHER_RE = re.compile(r"님|팀|담당")
_ON_REQUEST_RE = re.compile(
    r"(?:원하시면|원하면|필요하시면|필요하면|말씀\s?주시면|말씀해\s?주시면)[^\n]*?(?:겠습니다|겠어요|게요|겠음)"
)
#: "끝났는지 확인되지 않았습니다" reports a completion state the bot could
#: have looked up itself, so it counts as a skipped check too.
_UNCHECKED_RE = re.compile(
    r"아직[^\n.]{0,20}?(?:(?:확인|조회|검증|점검|대조|테스트|시험)(?:은|는|을|를)?\s?(?:하지|해\s?보지)"
    r"|보지|돌리지|돌려\s?보지|열지|읽지)\s?(?:않았(?!던)|않음|않은|못했(?!던)|못함|못한)"
    r"|(?:확인|조회|검증)(?:하지|해\s?보지)\s?(?:않았(?!던|다고|다는|으면|다면)|않음)"
    r"|(?:확인|조회|검증)(?:은|는|을|를)?\s?(?:아직\s?)?안\s?(?:했|함|해\s?봤)"
    r"|(?:끝났|됐|되었|반영됐|완료됐|돌았|살아\s?있)는지\s?(?:는\s?)?(?:확인|파악)(?:이|이\s?)?\s?(?:되지|안\s?)\s?(?:않았|됐|됩니다|않습니다)"
)
#: "the server did not check the certificate" describes a system or another
#: person, not a step the bot skipped.
_UNCHECKED_OTHER_SUBJECT_RE = re.compile(
    r"(?:코드|스크립트|서비스|DAG|앱|서버|훅|시스템|함수|클라이언트|님|사용자|담당자|고객|팀)(?:이|가|은|는|께서)\s"
)
_HANGUL_BASE = 0xAC00
_HANGUL_FINALS = 28
_FINAL_RIEUL = 8
#: "-ㄹ까요" endings that wonder aloud instead of asking the person to decide.
_RHETORICAL_STEMS = ("일", "럴", "있을", "없을", "했을", "였을", "됐을", "도와드릴")
_NONE_LEFT_RE = re.compile(r"없(?:습니다|어요|음|다)")
_WATCH_TAG_RE = re.compile(r"\[\[WATCH:")


#: "왜 그랬을까요", "뭐 먹을까요" ask an open question, not leave to act.
_OPEN_QUESTION_RE = re.compile(r"(?:^|\s)(?:왜|뭐|무엇|무슨|어디|어디서|언제|누가|누구|어느|어떤)(?:\s|$|를|을|가|이|에)")


def _asks_to_proceed(line: str) -> str | None:
    """The "-ㄹ까요" question in `line`, if it asks the person whether to act."""
    for match in re.finditer(r"([가-힣]+)까요", line):
        if _OPEN_QUESTION_RE.search(line[: match.start()]):
            continue
        stem = match.group(1)
        if (ord(stem[-1]) - _HANGUL_BASE) % _HANGUL_FINALS != _FINAL_RIEUL:
            continue
        if stem.endswith(_RHETORICAL_STEMS):
            continue
        return match.group(0)
    return None


def deferred(turn: Turn) -> str | None:
    """The offending line, if the answer hands a check or a reversible next
    step back to the person instead of doing it this turn.

    A lookup is never approval work, so `[[ASK]]` alone does not excuse one;
    it does when the same text names approval work. A check that can only be
    made later is excused by the `[[WATCH: ...]]` that registers it. A question
    about acting is judged on owner turns only: other tiers may lack the tool
    to act.
    """
    answer = turn.answer
    if not answer:
        return None
    lines = [
        _QUOTED.sub("", line) for line in answer.splitlines() if line.strip() and not _TAG_LINE.match(line)
    ]
    asked = _ledger.has_ask(answer)
    approval_wait = asked and bool(_APPROVAL_ACT_RE.search("\n".join(lines)))
    if not approval_wait and not _WATCH_TAG_RE.search(answer):
        for sentence in re.split(r"[.\n]", "\n".join(lines)):
            match = _UNCHECKED_RE.search(sentence)
            if not match or _NONE_LEFT_RE.search(sentence[match.end():]):
                continue
            if not _UNCHECKED_OTHER_SUBJECT_RE.search(sentence) and not _APPROVAL_ACT_RE.search(sentence):
                return sentence.strip()[:120]
    ending = lines[-2:]
    for line in ending:
        if _APPROVAL_ACT_RE.search(line):
            continue
        if _READ_ASK_RE.search(line):
            return line.strip()
        if _CHECK_NEEDED_RE.search(line) and not _CHECK_NEEDED_BY_OTHER_RE.search(line):
            return line.strip()
        if not asked and _ON_REQUEST_RE.search(line):
            return line.strip()
    if turn.is_owner_turn and not asked and not _APPROVAL_WORK_RE.search("\n".join(lines[-3:])):
        for line in ending:
            if _asks_to_proceed(line):
                return line.strip()
    return None


#: "<이름>님 턴" names the person instead of the role. The owner is profile
#: config, not a fixed person, so turn tiers are written as 오너 턴 / 요청자 턴.
_NAMED_TURN_RE = re.compile(r"[가-힣A-Za-z]{2,10}님\s?(?:의\s?)?턴")


def _owner_turn_re(env: Mapping[str, str]) -> re.Pattern[str] | None:
    """"<오너 이름> 턴", "<오너 이름> 본인 턴", "<오너 이름>이 아닌 사람의 턴"
    -- the owner named within a few characters before 턴, with or without 님.
    The name comes from OWNER_NAME (pipeline._engine_env), never hardcoded."""
    name = (env.get("OWNER_NAME") or "").strip()
    if len(name) < 2:
        return None
    return re.compile(re.escape(name) + r"[^.\n,]{0,10}?턴")


def named_turn(turn: Turn, env: Mapping[str, str] | None = None) -> str | None:
    """The first "<이름>님 턴" (or "<오너 이름> 턴") outside quotes, if any."""
    answer = turn.answer
    if not answer:
        return None
    owner_re = _owner_turn_re(os.environ if env is None else env)
    for line in answer.splitlines():
        if _TAG_LINE.match(line):
            continue
        bare = _QUOTED.sub("", line)
        for pattern in (_NAMED_TURN_RE, owner_re):
            hit = pattern.search(bare) if pattern else None
            if hit:
                return hit.group(0)
    return None


#: 폐기된 이름 목록은 프로필 데이터라 코드에 박지 않고 상태 디렉터리의
#: retired_names.txt (한 줄에 하나, # 주석) 에서 읽는다.
RETIRED_NAMES_FILE = "retired_names.txt"
STATE_DIR_ENV = "SCA_STATE_DIR"


def _retired_names(env: Mapping[str, str]) -> tuple[str, ...]:
    state = (env.get(STATE_DIR_ENV) or "").strip()
    if not state:
        return ()
    try:
        raw = (Path(state) / RETIRED_NAMES_FILE).read_text(encoding="utf-8")
    except OSError:
        return ()
    return tuple(
        s for s in (line.split("#", 1)[0].strip() for line in raw.splitlines()) if s
    )


def retired_name(turn: Turn, env: Mapping[str, str] | None = None) -> str | None:
    """The first retired name in the answer that the current request didn't name."""
    answer = turn.answer
    if not answer:
        return None
    names = _retired_names(os.environ if env is None else env)
    if not names:
        return None
    asked = _current_request(turn.user_prompt).casefold()
    body = "\n".join(l for l in answer.splitlines() if not _TAG_LINE.match(l)).casefold()
    for name in names:
        key = name.casefold()
        if key in body and key not in asked:
            return name
    return None


_ROW_TARGET_RE = re.compile(
    r"\d+(?:\s?[-~]\s?\d+)?\s?(?:행|줄)"
    r"(?:[^\n]{0,3}?(?:문구|원문|괄호|문장|표현|내용|구절|단락|항목)|\s?[\"“'])"
)
_DECISION_REQUEST_RE = re.compile(r"까요|주세요|주십시오|부탁드립니다|알려 ?주|정해 ?주")
#: A count of rows or lines ("107줄 → 35줄", "13행 모두") is a size, not a position.
_POSITION_RE = re.compile(
    r"(?<![\d,·])(?<!→)(?<!→ )\d+(?:\s?[·,]\s?\d+)*\s?행"
    r"(?!\s?(?:[은는이가을를]\s?)?(?:모두|전부|씩|짜리|중(?![가-힣])|이상|이하|→|\d+\s?열))"
    r"|\d+\s?번\s?(?:항목|행|줄)|(?<![A-Za-z0-9])[A-Z]\d{1,2}(?![A-Za-z0-9])"
)
#: Not item codes: cloud/product names and quarter or heading labels.
_NOT_ITEM_CODE_RE = re.compile(r"S3|Q[1-4]|H[12]|W\d+|K8|P[0-4]|A[3-5]|M[1-4]|L[47]|F1|V\d+|T[1-3]|C1|N1|X1")


_REPLY_BY_POSITION_RE = re.compile(r"(?:행|항목)\s?번호별로|번호로\s?알려")
_ITEM_CODE_RE = re.compile(r"[A-Z]\d{1,2}")
#: Hangul words after a code that read as an action or particle, not a title.
_NOT_TITLE_WORD_RE = re.compile(
    r"(?:다음|지금|먼저|바로|우선|이어서|그대로|전부|모두|다시|같이)$"
    r"|(?:으로|에서|까지|부터|[로에은는를을가이도만])$"
)


def _is_titled_code(text: str, match: re.Match[str]) -> bool:
    """A lone item code followed by its title names the item, so it is identifiable."""
    if not _ITEM_CODE_RE.fullmatch(match.group(0)):
        return False
    if re.search(r"[,·]\s*$", text[: match.start()]):
        return False
    tail = text[match.end():]
    if re.match(r"\s*[,·]", tail):
        return False
    hit = re.match(r"(?:\.\s+|\s+)([가-힣]{2,})", tail)
    if hit:
        return not _NOT_TITLE_WORD_RE.search(hit.group(1))
    return bool(re.match(r"\.\s+[A-Za-z]{2,}|\s+[a-z][a-z0-9]*-[\w-]+", tail))


def _position_ref_lines(answer: str) -> list[tuple[str, bool]]:
    """Judgeable lines, each flagged when it is a question or decision request."""
    kept: list[tuple[str, bool]] = []
    in_code = False
    pending_ask = False
    for raw in reversed(answer.splitlines()):
        line = raw.strip()
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not line or line.startswith(">"):
            continue
        if _TAG_LINE.match(line):
            pending_ask = pending_ask or ASK_TAG in line
            continue
        core = line.rstrip("*").rstrip()
        is_question = (
            pending_ask
            or ASK_TAG in line
            or core.endswith("?")
            or bool(_DECISION_REQUEST_RE.search(line))
            or (line.startswith("**") and line.endswith("**") and "?" in line)
        )
        pending_ask = False
        kept.append((line, is_question))
    kept.reverse()
    return kept


def position_ref(turn: Turn) -> str | None:
    """The phrase that points at a target by row, line, or item code.

    The reader cannot open the file, so "row 55" or "B5" says nothing.
    """
    for line, is_question in _position_ref_lines(turn.answer):
        spans = [m.span() for m in _QUOTED.finditer(line)]
        for match in _ROW_TARGET_RE.finditer(line):
            if not any(start <= match.start() < end for start, end in spans):
                return match.group(0)[:60]
        if not is_question:
            continue
        bare = _QUOTED.sub("", line)
        for match in _POSITION_RE.finditer(bare):
            if _NOT_ITEM_CODE_RE.fullmatch(match.group(0)):
                continue
            if _is_titled_code(bare, match):
                continue
            return match.group(0)[:60]
        reply = _REPLY_BY_POSITION_RE.search(bare)
        if reply:
            return reply.group(0)[:60]
    return None


_FIX_CLAIM_RE = re.compile(
    r"재발\s?방지(?!\s?(?:를|가)?\s?(?:못|안|않|되지|하지|없))"
    r"|재발[^.\n]{0,6}(?:막|차단|안 ?나)"
    r"|해결(?:함|됨|했|되었|됐)"
    r"|(?:막았|차단했|차단함|막음)"
)
_FIX_NEGATED_RE = re.compile(r"(?:막혀|막지|해결되지|해결 ?안|해결하지)\s?(?:있지 ?않|못|않|안)")
_WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_BASH_WRITE_RE = re.compile(
    r"(?<![<>&\d])>{1,2}(?!&)\s*[^\s&|;]+|\btee\b|\bsed\s+-i|\bcp\s|\bmv\s|\bchmod\s|\bln\s+-s|"
    r"launchctl\s+(?:load|bootstrap)"
)
_DOC_PATH_RE = re.compile(r"/persona/|/knowledge/|/memory/|/prompts/|/wiki/|\.md\b")
_FAIL_TARGET_RE = re.compile(
    r"\b\d{1,3}(?:\.\d{1,3}){3}\b|[A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)+"
)
_BYPASS_OPT_RE = re.compile(
    r"\b(?:ssh|scp|sftp|rsync)\b[^;&|\n]*?(?:\s-[FiS]\s?\S|\s-o\s*['\"]?Identit|\s-e\s*['\"]?ssh\s[^'\"]*-[Fi]\s)"
)
_SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||[;\n|]")
_FAIL_WORD_RE = re.compile(r"denied|거부|실패|error|에러|오류|timeout|타임아웃|안 ?됨|불가|막힘", re.IGNORECASE)


def _write_target(call: ToolCall) -> str | None:
    """The path/command a write touched, or None when the call only reads."""
    if call.name in _WRITE_TOOLS:
        return str(call.input.get("file_path") or call.input.get("notebook_path") or "?")
    if call.name == "Bash":
        cmd = str(call.input.get("command") or "")
        cmd = re.sub(r"\d?>\s*/dev/null|2>&1", "", cmd)
        # 게시·적용 예약은 고친 것이 아니라 내보낸 것이다. 그 뒤 재시험을 요구하지 않는다
        if "apply-request" in cmd or re.search(r"\bgit\s+(?:commit|push)|\bgh\s+pr\b|apply\.sh", cmd):
            return None
        # /tmp 스크래치 파일 쓰기는 고친 것이 아니다
        cmd = re.sub(r">{1,2}\s*['\"]?(?:/tmp|/private/tmp|\$TMPDIR)/\S*", "", cmd)
        if _BASH_WRITE_RE.search(cmd) or re.search(r"\.write(?:_text)?\(|open\([^)]*['\"][wa]['\"]", cmd):
            return cmd
    return None


def fix_unverified(turn: Turn) -> str | None:
    answer = "\n".join(ln for ln in turn.answer.splitlines() if not _TAG_LINE.match(ln))
    claim = _FIX_CLAIM_RE.search(answer)
    if not claim or _FIX_NEGATED_RE.search(answer[max(0, claim.start() - 12): claim.end() + 12]):
        return None
    calls = turn.tool_calls
    writes = [(i, t) for i, c in enumerate(calls) if (t := _write_target(c)) is not None]
    if not writes:
        return None
    if all(_DOC_PATH_RE.search(t) and "\n" not in t and len(t) < 300 for _, t in writes):
        return f'doc_only:"{claim.group(0)}"'
    last = writes[-1][0]
    after = [c for c in calls[last + 1:] if c.name == "Bash" or c.name.startswith("mcp__")]
    if not after:
        return f'no_recheck:"{claim.group(0)}"'
    request = _current_request(turn.user_prompt)
    if _FAIL_WORD_RE.search(request):
        targets = {m.group(0) for m in _FAIL_TARGET_RE.finditer(request)}
        # 호스트, IP, 파일처럼 점이 든 대상만 본다. 티켓 번호 같은 식별자는 재현 대상이 아니다
        targets = {t for t in targets if "." in t}
        blob = "\n".join(_input_blob(c.input) for c in after)
        missed = sorted(t for t in targets if t not in blob)
        if missed:
            return f'target_miss:{",".join(missed[:5])}'
        segments = [seg for c in after for seg in _SEGMENT_SPLIT_RE.split(_input_blob(c.input))]
        bypassed = sorted(
            t for t in targets
            if not any(t in seg and not _BYPASS_OPT_RE.search(seg) for seg in segments)
        )
        if bypassed:
            return f'target_bypass:{",".join(bypassed[:5])}'
    return None


_HANDOFF_WALL_RE = re.compile(r"권한\s?밖|이\s?턴[^.\n]{0,12}(?:할\s?수\s?없|안\s?돼|불가)")
_HANDOFF_ASK_RE = re.compile(
    r"(?:요청해\s?주세요|요청해\s?주시|문의해\s?주세요|확인해\s?주세요|확인을\s?요청해\s?주|"
    r"부탁드려요|부탁드립니다|직접\s?돌려\s?주|다시\s?불러\s?주)"
)
#: Claude Code's own tool-permission denial strings, plus the Korean
#: equivalents a bot might render them as. Not AWS- or any-vendor-specific.
# Codex reports a sandbox refusal as ``patch rejected: writing is blocked by
# read-only sandbox; rejected by user approval settings``, which carries no
# ``permission denied`` phrase.
_DENIED_RE = re.compile(
    r"has been denied|Permission to use|권한이 거부|permission denied|"
    r"writing is blocked by [^\n]*sandbox|rejected by user approval settings",
    re.IGNORECASE,
)
_HANDOFF_WINDOW = 120


def handoff(turn: Turn) -> str | None:
    """The sentence, if the answer hands a request to a person by claiming
    it's out of bounds, when nothing this turn actually hit a permission
    wall. A real denial in any tool result means the block was genuine, so
    that case passes."""
    answer = turn.answer
    if not answer:
        return None
    # On a full-authority turn a guard denial is the cue to find another path
    # in the same turn, not a reason to hand the call back.
    if not turn.is_full_authority and any(_DENIED_RE.search(call.result) for call in turn.tool_calls):
        return None
    lines = [line for line in answer.splitlines() if line.strip() and not _TAG_LINE.match(line)]
    text = _QUOTED.sub("", " ".join(line.strip() for line in lines))
    for match in _HANDOFF_WALL_RE.finditer(text):
        window = text[max(0, match.start() - _HANDOFF_WINDOW) : match.end() + _HANDOFF_WINDOW]
        if _HANDOFF_ASK_RE.search(window):
            return window.strip()[:140]
    return None


def left_pending(turn: Turn) -> str | None:
    """The phrase, if an owner turn's answer leaves work open or hands a
    reversible decision back without an `[[ASK]]` approval wait."""
    if not turn.is_owner_turn or not turn.answer or _ledger.has_ask(turn.answer):
        return None
    return _ledger.left_hit(turn.answer)


_READ_TOOLS = frozenset({"Read", "Grep", "Glob"})


def _is_work(call: ToolCall) -> bool:
    """False for a call that only writes or rereads a rule, note or memory file."""
    if call.name in _WRITE_TOOLS or call.name in _READ_TOOLS:
        target = str(call.input.get("file_path") or call.input.get("notebook_path") or call.input.get("path") or "")
        return not _DOC_PATH_RE.search(target)
    if call.name == "Bash":
        return not _DOC_PATH_RE.search(str(call.input.get("command") or ""))
    return True


def ledger_unworked(turn: Turn) -> str | None:
    """The open items, if the previous answer left work open and this owner
    turn ends without doing any of it (writing a rule or note file is not
    doing the work, so such a call does not count)."""
    if not turn.is_owner_turn or not turn.pending_ledger or _ledger.has_ask(turn.answer):
        return None
    if any(_is_work(call) for call in turn.tool_calls):
        return None
    if _is_new_instruction(_current_request(turn.user_prompt), turn.pending_ledger):
        return None
    return " | ".join(turn.pending_ledger)[:400]


#: A live request that only says "carry on" points at the open items even
#: though it shares no word with them.
_CONTINUE_RE = re.compile(r"계속|마저|이어서?|남은|나머지|아까|그거|그것|다시|재시도|진행|continue|go on", re.I)
_PARTICLE_TAIL_RE = re.compile(r"(?:으로|에서|에게|까지|부터|이랑|하고|은|는|이|가|을|를|의|에|로|와|과|도|만)$")
_WORD_RE = re.compile(r"[0-9A-Za-z가-힣]{2,}")


def _content_words(text: str) -> set[str]:
    words = set()
    for raw in _WORD_RE.findall(text.casefold()):
        word = _PARTICLE_TAIL_RE.sub("", raw)
        if len(word) >= 2:
            words.add(word)
    return words


def _is_new_instruction(request: str, items: tuple[str, ...]) -> bool:
    """True when the owner's live request asks for something other than the
    open items: it carries its own content and shares no word with them.
    Answering that request is the turn's work; the ledger waits. Without this
    an unrelated question is blocked and the model goes back to the stale item
    instead of answering it."""
    if not request or _CONTINUE_RE.search(request):
        return False
    asked = _content_words(request)
    if len(asked) < 2:
        return False
    open_words = _content_words(" ".join(items))
    return not any(a == o or a in o or o in a for a in asked for o in open_words)


#: gave_up blocks a turn at most this many times; see gave_up().
GAVE_UP_MAX_BLOCKS = 1
#: Summary-style endings ("확인 못 함", "조회하지 않아 확인 못 함") count too: not
#: trying reads the same to the asker as trying and failing.
#: The 못 함/안 함/불가 forms take a particle when they name an earlier state
#: instead of declaring one now ("확인 못 함으로 넘겼던 두 건을 조회했고"), which is a
#: report of a lookup already done — without the exclusion the judgment fires on
#: the very answer that went back and ran the lookup.
_GAVE_UP_RE = re.compile(
    r"(조회|확인|열람)"
    r"(하지\s?못|하지\s?않아|할 수 없었"
    r"|\s?못\s?함(?![으을은이에과와])"
    r"|\s?안\s?함(?![으을은이에과와])"
    r"|\s?불가(?![으을은이에과와]))"
    r"[^\n]{0,20}"
)


def gave_up(turn: Turn) -> str | None:
    """The offending phrase, if the answer admits a lookup failed and the
    same tool wasn't called again this turn to try a different way in."""
    answer = turn.answer
    if not answer:
        return None
    match = _GAVE_UP_RE.search(_QUOTED.sub("", answer))
    if not match:
        return None
    # Bash is too generic for a call count to mean "tried another way", so the
    # phrase always flags and decide() blocks it once only (GAVE_UP_MAX_BLOCKS).
    return match.group(0)


_STOPPED_RE = re.compile(
    r"(실행|처리|삭제|해지|진행|반영|적용|전환|시험|테스트|검증|점검|완료)"
    r"(하지 못|할 수 없|을 못|를 못|못\s?했)[^\n]{0,20}"
    r"|(시험|테스트|검증|점검|작업|확인)[^\n.]{0,12}(끝내지|마치지|끝나지)\s?(못|않)[^\n]{0,20}"
    r"|(수단|방법|경로|권한)(이|은)\s?없[^\n]{0,20}|(수단|방법|경로|권한)\s?없음[^\n]{0,20}"
)


def stopped_unfinished(turn: Turn) -> str | None:
    """The offending phrase, if the answer ends a do-it task by saying the
    action couldn't be done or there's no means to do it. An answer that
    explicitly waits on a human decision (`[[ASK]]`) is left alone."""
    answer = turn.answer
    if not answer or _ASK_LINE_RE.search(answer):
        return None
    match = _STOPPED_RE.search(_QUOTED.sub("", answer))
    return match.group(0) if match else None


_PAST_CONVERSATION_END = "===== 여기까지가 지난 대화다 ====="
_CURRENT_SLACK_LINE_RE = re.compile(
    r"^\s*\[(?:\d{1,2}:\d{2}(?::\d{2})?)[^\]]*\]\n(?P<body>[\s\S]*)\Z",
    re.MULTILINE,
)
_OWNER_AUTHORIZATION_RE = re.compile(
    r"(?:완료까지|끝까지|즉시|긴급|재발\s*방지|"
    r"(?:해결|조치|진행|적용|반영|수정|복구|고쳐|올려|보내)\s*(?:해라|할\s*것|해\s*줘|해\s*주세요|해))"
)
_SHORT_APPROVAL_RE = re.compile(r"^(?:완|완료|승인|진행|응|네|예|ㅇㅇ|좋아|그래)[.!\s]*$")
_ASK_APPROVAL_AGAIN_RE = re.compile(
    r"(?:(?:올릴|보낼|진행할|반영할|적용할)까요|"
    r"승인(?:해|하여|을\s*해|\s*부탁|\s*필요)|"
    r"(?:진행|반영|적용|push|푸시|올리|보내)[^\n]{0,24}(?:(?:할|릴)까요|승인해\s*주세요|승인\s*부탁))",
    re.IGNORECASE,
)


def _current_request(user_prompt: str) -> str:
    """Returns only the live Slack input from the assembled prompt.

    The engine wraps the request with policy text and a past-conversation
    transcript. Searching the whole prompt for an authorization word makes
    every turn look pre-approved, so the guard deliberately starts after the
    transcript terminator and then takes the final timestamped Slack block.
    """
    text = user_prompt.rsplit(_PAST_CONVERSATION_END, 1)[-1]
    # The current Slack line follows request metadata even when there is no
    # past-conversation block. Search from any line boundary, while keeping
    # the first match: a timestamp quoted inside the current message belongs
    # to its body and must not replace the live request boundary.
    match = _CURRENT_SLACK_LINE_RE.search(text)
    return (match.group("body") if match else text).strip()


def redundant_approval(turn: Turn) -> str | None:
    """Blocks a second approval request when this turn already authorizes it.

    Human-only authentication instructions remain valid: this check targets
    answers that ask permission to execute, not answers that ask the person to
    complete an identity-provider step only they can perform.
    """
    if not turn.is_owner_turn:
        return None
    request = _current_request(turn.user_prompt)
    # A current message can quote an older timestamped Slack line. Words in
    # that quote are evidence, not fresh authorization; only the text before
    # the first nested timestamp can authorize execution.
    authorization_text = re.split(r"\n\[\d{1,2}:\d{2}(?::\d{2})?[^\]]*\]\n", request, maxsplit=1)[0]
    if not (
        _SHORT_APPROVAL_RE.fullmatch(authorization_text)
        or _OWNER_AUTHORIZATION_RE.search(authorization_text)
    ):
        return None
    match = _ASK_APPROVAL_AGAIN_RE.search(_QUOTED.sub("", turn.answer))
    return match.group(0) if match else None


#: An inability claim. The judgment's weight is on "zero tool calls this
#: turn", not on this list: any turn that called a tool at all passes, so the
#: list only has to catch how an inability is phrased, not every variant of
#: a wrong answer.
_UNABLE_RE = re.compile(
    r"(볼|알|열|읽을|확인할|조회할|판단할|평가할|파악할|접근할|열람할|비교할|확인될)\s?수(가|는|도)?\s?없"
    r"|(보|알|열|읽|확인하|조회하|열람하|파악하|평가하|판단하)지\s?못"
    r"|(확인|조회|열람|평가|판단|파악)\s?불가"
    r"|(평가|판단|확인|조회|열람|파악|비교|검토|분석)(는|은|도)?\s?못\s?(함|했|해|합니다|해요)"
    r"|못\s?(봄|봤|봐서|봅니다|봐요)"
)


def unable_unlooked(turn: Turn) -> str | None:
    """The inability phrase, if the answer claims it can't see, open, or
    tell something and this turn called no tool at all.

    One tool call of any kind passes: whether that lookup was the right one
    is other judgments' concern. A silent reply is exempt."""
    answer = turn.answer
    if not answer or turn.tool_calls or "[[침묵]]" in answer:
        return None
    for line in answer.splitlines():
        if _TAG_LINE.match(line):
            continue
        match = _UNABLE_RE.search(_QUOTED.sub("", line))
        if match:
            return match.group(0)
    return None


_NOT_OPENED_RE = re.compile(r"(열어\s?보지|읽어\s?보지|열람하지|열지|읽지)\s*(않|못)[^\n]{0,30}")
_NOT_OPENED_TARGET_RE = re.compile(r"(판단|대조|확인|본문|내용|완료조건|있는지|없는지|안내)")
#: A past-tense confession carries no target word of its own ("원본 메시지를 열어
#: 보지 않아 이름까지는 모릅니다"), so it is matched separately.
_NOT_OPENED_PAST_RE = re.compile(
    r"(열어\s?보지|읽어\s?보지|열람하지|열지|읽지)\s*(않았(?!다고|다는)|않아서|않아\s|못했(?!다고|다는)|못해|못한|않음|못함)[^\n]{0,30}"
)
_NOT_OPENED_SOURCE_RE = re.compile(r"(모르|모릅|알 수 없|알지 못|원본|원문|첨부|이름까지)")
#: "the server didn't read the config" has a system as subject, not the
#: model skipping a step — exempt so a legitimate system-failure
#: description isn't misread as a confession.
_NOT_OPENED_SYSTEM_RE = re.compile(r"(코드|스크립트|서비스|DAG|앱|서버|훅|봇)(가|는|이|은)[^.\n]{0,20}(읽|열)")


def not_opened(turn: Turn) -> str | None:
    """The offending phrase, if the answer says it skipped opening
    something (a thread, a doc, an attachment) that bears on judgment,
    content, or a completion check."""
    answer = turn.answer
    if not answer:
        return None
    for sentence in re.split(r"[.\n]", _QUOTED.sub("", answer)):
        match = _NOT_OPENED_RE.search(sentence)
        if match and not _NOT_OPENED_TARGET_RE.search(sentence):
            past = _NOT_OPENED_PAST_RE.search(sentence)
            match = past if past and _NOT_OPENED_SOURCE_RE.search(sentence) else None
        if not match or _NOT_OPENED_SYSTEM_RE.search(sentence):
            continue
        return match.group(0)
    return None


_READY_RE = re.compile(
    r"(수집\s?되었|수집\s?됐|수집했|수집한|올라왔|올려\s?뒀|올렸으니|업로드\s?됐|업로드\s?되었|받아\s?뒀|받았으니|"
    r"생겼으니|준비\s?됐|준비\s?되었|이제[^\n]{0,20}(있으니|생겼|됐으니|되었으니|있어)|수집됨|업로드됨|준비됨|올라옴)"
)
_ABSENCE_RE = re.compile(
    r"(수집되지 않|수집이 안|기록이 없|로그가 없|로그는 없|흔적이 (없|남지 않)|측정할 수 없|잴 수 없|"
    r"존재하지 않|남아 있지 않|남지 않|찾을 수 없|이벤트가 없|이벤트는 없|0건이라|"
    r"(로그|기록|이벤트|흔적)\s?없음|측정\s?불가)"
)
_OPEN_ARTIFACT_RE = re.compile(
    r"(aws\s+s3|sqlite3|gsutil|s3\s+cp|s3\s+ls|s3\s+sync|curl\s[^\n]*-o\s|\.sqlite|\.csv|\.parquet|\.log\b|\.jsonl\b)"
)
#: Generic file/artifact-opening tools. A profile with its own reader tool
#: (e.g. an MCP file-read server) widens this via its own registered rule
#: rather than editing this tuple.
_ARTIFACT_OPENING_TOOLS = ("Read", "NotebookRead")


def absence_unopened(turn: Turn) -> str | None:
    """The offending sentence, if the person said some artifact just
    became available this turn and the answer concludes it's absent
    without the turn opening a single file or running an artifact-reading
    command to check."""
    answer, ask = turn.answer, turn.user_prompt
    if not answer or not ask or ask.lstrip().startswith(STOP_HOOK_FEEDBACK_PREFIX) or not _READY_RE.search(ask):
        return None
    for sentence in re.split(r"[.\n]", _QUOTED.sub("", answer)):
        match = _ABSENCE_RE.search(sentence)
        if not match:
            continue
        for call in turn.tool_calls:
            if call.name in _ARTIFACT_OPENING_TOOLS or _OPEN_ARTIFACT_RE.search(_input_blob(call.input)):
                return None
        return sentence.strip()[:120]
    return None


_DECISION_MARK_RE = re.compile(
    r"^\s*#{1,4}\s*(제안|추천|옵션|방안|비교|선택지)|^\s*\|\s*(번호|옵션|방안)\s*\|", re.MULTILINE
)
_ASK_LINE_RE = re.compile(r"^[ \t]*\[\[ASK\]\][ \t]*$", re.MULTILINE)


#: A Bash call that ran the claude CLI with `--model <...advisor...>`. A session
#: with the Agent tool disabled can only reach the advisor through the CLI, and
#: that call counts as the same advisor call.
_CLI_ADVISOR_RE = re.compile(r"\bclaude\b[^\n|;&]*--model[ =]\S*")


def _is_advisor_call(call: ToolCall, hint: str) -> bool:
    if call.name in ("Agent", "Task"):
        # The default advisor worker carries its model in the --agents
        # definition, so the call itself names only the worker.
        if call.input.get("subagent_type") == "advisor":
            return True
        return hint in str(call.input.get("model") or "")
    if call.name == "Bash":
        m = _CLI_ADVISOR_RE.search(str(call.input.get("command") or ""))
        return bool(m and hint in m.group(0))
    return False


def advisor_skipped(turn: Turn, *, advisor_model_hint: str = "fable") -> bool:
    """True when this channel requires an advisor call before a decision
    ships, the answer reads as asking for / stating a decision, and no call
    this turn used the advisor model — an `Agent`/`Task` call, or a Bash call
    running the claude CLI with `--model` set to the advisor model."""
    if not turn.answer or not turn.is_advisor_channel:
        return False
    if not _ASK_LINE_RE.search(turn.answer) and not _DECISION_MARK_RE.search(turn.answer):
        return False
    return not any(_is_advisor_call(call, advisor_model_hint) for call in turn.tool_calls)


#: Default signals for "the answer leans on a document". A doc-source MCP
#: tool (notion.*) or a doc link in the answer. These are organization-neutral
#: defaults — a profile plugin that uses a different doc store can register a
#: replacement rule rather than this module naming its tool, the same way
#: advisor_skipped's model hint is a parameter, not a hardcoded org model.
_DOC_TOOL_RE = re.compile(r"notion", re.IGNORECASE)
_DOC_LINK_RE = re.compile(r"notion\.(?:so|com)/", re.IGNORECASE)
#: Default signal for "the answer cites the code host". GitHub is the common
#: default; an org on a different host registers its own rule.
_CODE_HOST_LINK_RE = re.compile(r"github\.com/", re.IGNORECASE)
#: Default signals for "a code lookup happened this turn": a git/gh command
#: (bare or via a read wrapper like gh_read.sh), or a path under a code
#: checkout. The bare `git`/`gh`/`/Projects/` forms match any org; a wrapper
#: name an org adds is caught by the `_read.sh` tail.
_CODE_BASH_RE = re.compile(r"(?:^|[\s;&|(])(?:gh|git)\s|/Projects/|_read\.sh\b")
_CODE_PATH_RE = re.compile(r"/Projects/")
#: Doc words that, when they open the first paragraph, mark a doc-centered
#: answer even if a code-host link appears first by position.
_DOC_WORD_RE = re.compile(r"트래커|노션|notion|PRD|문서", re.IGNORECASE)


def _doc_basis(turn: Turn) -> bool:
    if any(_DOC_TOOL_RE.search(call.name) for call in turn.tool_calls):
        return True
    return bool(_DOC_LINK_RE.search(turn.answer))


def _code_looked_up(turn: Turn) -> bool:
    for call in turn.tool_calls:
        if call.name == "Bash" and _CODE_BASH_RE.search(str(call.input.get("command") or "")):
            return True
        if call.name in ("Read", "Grep", "Glob") and _CODE_PATH_RE.search(_input_blob(call.input)):
            return True
    return False


def code_first_doc_only(turn: Turn) -> str | None:
    """What's missing, if a code-first channel's answer leans on documents
    without the code lookup / code-host link / code-led ordering the channel
    requires — else None.

    A doc-based answer (a doc tool or doc link) must also show this turn looked
    at the code and cite the code host, with the code leading over the doc
    rather than the doc framing the answer. Only fires in a channel the caller resolved as
    code-first; a bot with none configured never trips it.
    """
    if not turn.answer or not turn.is_code_first_channel:
        return None
    if not _doc_basis(turn):
        return None
    answer = turn.answer
    host_link = _CODE_HOST_LINK_RE.search(answer)
    doc_link = _DOC_LINK_RE.search(answer)
    # Code leads only if the code-host link comes before the doc link (or there
    # is no doc link), and the first paragraph doesn't open on a doc word.
    code_lead = host_link is not None and (doc_link is None or host_link.start() < doc_link.start())
    if _DOC_WORD_RE.search(answer.strip().split("\n\n", 1)[0]):
        code_lead = False
    if _code_looked_up(turn) and host_link and code_lead:
        return None
    missing: list[str] = []
    if not _code_looked_up(turn):
        missing.append("코드 조회 없음")
    if not host_link:
        missing.append("소스 저장소 링크 없음")
    elif not code_lead:
        missing.append("문서 중심 서술")
    return " / ".join(missing)


_UNCONFIRMED_RE = re.compile(
    r"(확인하지 못|확인되지 않|확인 못|조회하지 못|막혀 있|조회가 막|권한이 없|"
    r"반영되지 않|계속 차단|쓰기가 [^.\n]{0,12}차단|확인\s?불가|조회\s?불가)"
)
#: 6+ char dotted/dashed/underscored identifiers — bucket names, resource
#: ARNs, dag ids, anything specific enough that seeing it again means the
#: same target was actually retried, not just the same tool used elsewhere.
_IDENT_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[_.\-][A-Za-z0-9]+)+")


def _call_targets(call: ToolCall) -> set[str]:
    return {token for token in _IDENT_RE.findall(_input_blob(call.input)) if len(token) >= 6}


def denied_unretried(turn: Turn) -> str | None:
    """One target identifier, if the answer carries an unconfirmed-style
    statement and a tool call naming that target was denied this turn
    with no later call retrying the same target a different way."""
    if not turn.answer or not _UNCONFIRMED_RE.search(_QUOTED.sub("", turn.answer)):
        return None
    calls = turn.tool_calls
    for i, call in enumerate(calls):
        if not _DENIED_RE.search(call.result):
            continue
        targets = _call_targets(call)
        if not targets:
            continue
        # A second call denied in the same way is not recovery, so require a
        # later non-denied result for the same target.
        recovered = any(
            (_call_targets(other) & targets)
            and bool(other.result.strip())
            and not _DENIED_RE.search(other.result)
            for other in calls[i + 1 :]
        )
        if not recovered:
            return next(iter(sorted(targets)))
    return None


_CLAIM_MARK_RE = re.compile(
    r"원인|원천|때문|읽어|읽는|참조|수집|계산|적재|계보|합계|비율|건수|\d{2,}|[A-Za-z][A-Za-z0-9]*(?:[_.][A-Za-z0-9]+)+"
)
#: The trailing group must end on a digit, not a comma — "48291," in a
#: sentence like "건수는 48291, 원인은..." must not swallow the comma into
#: the match, or it stops matching the same number's bare form elsewhere.
_NUM_RE = re.compile(r"(?<![\w.])\d(?:[\d,]*\d)?(?:\.\d+)?")
#: Below this length, needs_verification() doesn't bother — a short answer
#: has no room for an unsupported claim worth flagging, and running the
#: check on every reply costs a model call and a rewrite round trip.
VERIFY_MIN_LEN = 400
#: Length is the wrong gate for one shape of claim: a self-assessment ratio
#: ("준수율이 아직 100%가 아님", "정확도 24/24") fits in one short line and is
#: exactly the sentence no tool result backs, so an answer matching this runs
#: the check whatever its length.
_SELF_RATE_RE = re.compile(
    r"(?:준수율|정확도|성공률|품질\s*점수|재현율|일치율)"
    r"|(?<![\w.])\d{1,3}(?:\.\d+)?\s*(?:%|퍼센트)"
    r"|(?<![\w.])\d{1,4}\s*/\s*\d{1,4}(?![\w.])"
)
#: The verify judgment blocks a turn at most this many times before the
#: `prior_flagged` filter starts.
VERIFY_MAX_BLOCKS = 1
#: Hard cap on verify blocks. Past VERIFY_MAX_BLOCKS the check keeps running
#: rather than being skipped, but blocks only on sentences new in the rewrite
#: (`prior_drafts`) that no earlier block flagged (`prior_flagged`), so a
#: rewrite can't keep bouncing on the same claim.
VERIFY_HARD_MAX_BLOCKS = 2
#: Env var that overrides VERIFY_HARD_MAX_BLOCKS.
VERIFY_MAX_BLOCKS_ENV = "SCA_FINISH_VERIFY_MAX_BLOCKS"
#: Seconds the nested model call may take.
VERIFY_TIMEOUT = 90
#: Cap on tool-result text handed to the model.
VERIFY_EVIDENCE_CHARS = 120_000
#: Per-tool-result cap, so one huge dump can't crowd out the rest.
VERIFY_CHUNK_CHARS = 12_000
#: Cap on the user prompt included as evidence.
VERIFY_PROMPT_CHARS = 8_000
#: Cap on knowledge-file text included as evidence. The system prompt budget
#: is 64KiB (prompt/composer.py), so a full knowledge load can exceed this;
#: then paragraphs sharing identifiers with the answer are kept first, the
#: same packing pick_evidence does for tool results.
VERIFY_KNOWLEDGE_CHARS = 40_000
#: Env var naming the file that holds this turn's loaded knowledge text. The
#: engine runner writes it for the life of one engine call
#: (engine/runner.py) and the Stop hook reads it (guard/finish_hook.py).
KNOWLEDGE_FILE_ENV = "SCA_FINISH_KNOWLEDGE_FILE"
#: Default model for the nested check (settings: SCA_FINISH_VERIFY_MODEL).
VERIFY_DEFAULT_MODEL = "sonnet"
#: Set in the nested claude's env so a verify call never verifies itself.
VERIFY_NESTED_ENV = "SCA_VERIFY_NESTED"
_ANSWER_IDENT_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[_.][A-Za-z0-9]+)+")


def needs_verification(answer: str) -> bool:
    if "[[침묵]]" in (answer or ""):
        return False
    body = "\n".join(line for line in (answer or "").splitlines() if not _TAG_LINE.match(line))
    stripped = body.strip()
    if not stripped:
        return False
    # The publisher's footer arrives as quoted lines carrying its own numbers,
    # which the publisher produced rather than the model claiming them, so a
    # quoted line never triggers the self-assessment gate.
    prose = "\n".join(line for line in stripped.splitlines() if not line.lstrip().startswith(">"))
    if _SELF_RATE_RE.search(prose):
        return True
    return len(stripped) >= VERIFY_MIN_LEN and bool(_CLAIM_MARK_RE.search(body))


#: `answer, evidence text -> unsupported sentences`. The engine's Stop hook
#: uses `ModelClaimVerifier` (a nested `claude -p` call);
#: `heuristic_claim_verifier` is the subprocess-free default of the pure
#: `unsupported_claims()` function so unit tests never spawn a model.
ClaimVerifier = Callable[[str, str], Sequence[str]]


def heuristic_claim_verifier(answer: str, evidence: str) -> list[str]:
    """Flags sentences carrying a 2+ digit number that doesn't appear
    anywhere in this turn's tool-result text."""
    numbers_seen = set(_NUM_RE.findall(evidence))
    findings: list[str] = []
    for raw_sentence in re.split(r"[.\n]", _QUOTED.sub("", answer or "")):
        sentence = raw_sentence.strip()
        if not sentence or not _CLAIM_MARK_RE.search(sentence):
            continue
        numbers = [n for n in _NUM_RE.findall(sentence) if len(n.replace(",", "")) >= 2]
        if numbers and not any(n in numbers_seen for n in numbers):
            findings.append(sentence[:160])
    return findings[:3]


def _tool_result_text(turn: Turn) -> str:
    return "\n".join(call.result for call in turn.tool_calls if call.result)


def pick_evidence(answer: str, results: Sequence[str], *, limit: int = VERIFY_EVIDENCE_CHARS) -> str:
    """Tool results that fit under `limit`, preferring ones that share
    identifiers with the answer.

    Keeping only the *last* N chars would hide an earlier lookup the answer
    rested on, and the checker would then flag a grounded sentence. So when
    everything doesn't fit, results are ranked by how many of the answer's
    identifiers they contain (ties: later first) and packed greedily; the
    kept ones go out in session order.
    """
    chunks = [r[:VERIFY_CHUNK_CHARS] for r in results if r]
    if sum(len(c) for c in chunks) <= limit:
        return "\n".join(chunks)
    keys = {k for k in _ANSWER_IDENT_RE.findall(answer or "") if len(k) >= 4}
    keys |= set(re.findall(r"[A-Za-z_]{5,}", answer or ""))
    ranked = sorted(
        range(len(chunks)),
        key=lambda i: (sum(1 for k in keys if k in chunks[i]), i),
        reverse=True,
    )
    keep: set[int] = set()
    used = 0
    for i in ranked:
        if used + len(chunks[i]) > limit:
            continue
        keep.add(i)
        used += len(chunks[i])
    return "\n".join(chunks[i] for i in sorted(keep))


def pick_knowledge(answer: str, knowledge: str, *, limit: int = VERIFY_KNOWLEDGE_CHARS) -> str:
    """Knowledge text under `limit`: all of it when it fits, otherwise the
    blank-line-separated paragraphs that share the most identifiers with the
    answer, in their original order."""
    text = (knowledge or "").strip()
    if len(text) <= limit:
        return text
    paragraphs = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    return pick_evidence(answer, paragraphs, limit=limit)


#: Input fields that say what a call ran or opened, in the order shown.
_INPUT_FIELDS = ("command", "file_path", "notebook_path", "path", "pattern", "url", "query",
                 "sql", "subagent_type", "description", "old_string", "new_string", "content",
                 "prompt")
#: Per-field and total caps for the tool-input section.
VERIFY_INPUT_FIELD_CHARS = 400
VERIFY_INPUT_CHARS = 20_000


def tool_inputs_text(turn: Turn, *, limit: int = VERIFY_INPUT_CHARS) -> str:
    """One line per tool call: name and the input fields that say what it
    ran, opened or wrote. Without these the check sees only results, so a
    sentence like "edited X and restarted" has nothing to stand on."""
    lines: list[str] = []
    used = 0
    for i, call in enumerate(turn.tool_calls, start=1):
        parts = []
        for key in _INPUT_FIELDS:
            value = call.input.get(key) if isinstance(call.input, Mapping) else None
            if value in (None, ""):
                continue
            text = " ".join(str(value).split())
            if len(text) > VERIFY_INPUT_FIELD_CHARS:
                text = text[:VERIFY_INPUT_FIELD_CHARS] + " ..."
            parts.append(f"{key}={text}")
        if not parts:
            parts.append(_input_blob(call.input)[:VERIFY_INPUT_FIELD_CHARS])
        line = f"{i}. {call.name} " + " / ".join(parts)
        if used + len(line) > limit:
            lines.append(f"... 호출 {len(turn.tool_calls) - i + 1}건 생략")
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


def _turn_evidence(turn: Turn) -> str:
    results = [call.result for call in turn.tool_calls if call.result]
    prompt = (turn.user_prompt or "")[:VERIFY_PROMPT_CHARS]
    evidence = (prompt + "\n" if prompt else "") + pick_evidence(turn.answer, results)
    inputs = tool_inputs_text(turn)
    if inputs:
        evidence += "\n\n[이번 턴 도구 호출 입력]\n" + inputs
    knowledge = pick_knowledge(turn.answer, turn.knowledge)
    if knowledge:
        evidence += "\n\n[이번 턴 지침에 실린 지식 파일]\n" + knowledge
    return evidence


_VERIFY_PROMPT = (
    "아래 [근거] 는 한 봇이 이번 턴에 실행한 조회 결과와 사용자 입력이고, 끝에 붙은 "
    "[이번 턴 지침에 실린 지식 파일] 은 그 봇이 이번 턴 시스템 지침으로 받은 지식 파일 내용이다. "
    "[답] 은 그 봇이 게시하려는 답이다.\n"
    "[답] 에서 사실 주장 문장만 본다. 사실 주장은 수치, 원천과 계보, 원인, 있음과 없음, 누가 무엇을 했다는 귀속, "
    "실행했다는 보고다.\n"
    "그 중 [근거] 에서 직접 확인되지 않는 문장을 가려낸다. 결론을 좌우하는 문장부터 최대 3개만 낸다.\n"
    "확인하지 못했다는 한계 문장, 의견, 제안, 인사는 사실 주장이 아니므로 제외한다.\n"
    "[근거] 에 비슷한 단어가 있어도 문장이 말하는 관계 자체가 없으면 근거 없음이다. 예를 들어 "
    "A 정의만 조회했는데 답이 B 의 원천이 A 라고 하면 근거 없음이다.\n"
    "지식 파일에 적힌 코드표, 값과 이름의 대응, 용어 정의, 절차, 위치 같은 고정된 정의는 근거로 인정한다. "
    "답의 문장이 지식 파일의 그 정의를 옮겨 쓴 것이면 근거 있음이다.\n"
    "차단, 장애, 진행, 정지, 실패 같은 상태를 '~중', '현재', '지금' 처럼 지금 상태로 단정한 문장은 "
    "[근거] 의 조회 결과가 지금 그 상태임을 직접 보여 주지 않으면 근거 없음이다. 메모, 지식, 과거 기록에 "
    "날짜와 함께 적힌 상태는 지금 상태의 근거가 아니다. 이런 문장은 다른 문장보다 먼저 낸다.\n"
    "[이번 턴 도구 호출 입력] 은 봇이 이번 턴에 실행한 명령, 연 파일, 고친 내용이다. 무엇을 실행했다, "
    "어느 파일을 열었다, 어느 파일을 어떻게 고쳤다는 보고 문장은 이 입력으로 확인되면 근거 있음이다. "
    "그 실행의 결과, 수치, 상태는 조회 결과로만 판정한다.\n"
    "[근거] 에는 작업자(Agent)에게 맡긴 조회의 보고도 들어 있다. 보고에 실행한 쿼리나 도구와 그 결과 값이 "
    "함께 적혀 있으면 그 값은 조회 결과와 같이 근거로 인정한다. 보고끼리 값을 비교하거나 더한 문장도 "
    "각 값이 보고에 있으면 근거 있음이다.\n"
    'JSON 한 개만 답한다. 형식 {"unsupported": [{"sentence": "답의 문장 그대로", "why": "한 문장"}]}. '
    "없으면 빈 배열.\n\n"
)

#: The same nested call also judges work left open on an owner turn, so the
#: online check adds output lines rather than a second call.
_LEFT_QUESTION = (
    "[답] 이 소유자의 실행 지시에 대한 답이라고 보고 한 가지를 더 본다. 봇이 이번 턴에 스스로 할 수 있었는데 "
    "남겨 둔 일, 또는 봇이 판단해 실행할 수 있는 되돌릴 수 있는 결정을 소유자에게 넘긴 문장을 가려낸다. "
    "'남은 일 N건', '정해 주면 진행', '아직 안 함', 할 일 목록만 나열하고 끝내는 것이 그 예다. "
    "삭제, 외부 발송, 비용 발생, 운영 반영처럼 승인이 필요한 일을 이유와 함께 묻는 문장, 이미 끝낸 일을 보고하는 "
    "문장, 기능이나 개념을 설명하는 문장은 제외한다. 최대 3개.\n"
)
_VERIFY_PROMPT_WITH_LEFT = _VERIFY_PROMPT.replace(
    'JSON 한 개만 답한다. 형식 {"unsupported": [{"sentence": "답의 문장 그대로", "why": "한 문장"}]}. ',
    _LEFT_QUESTION + 'JSON 한 개만 답한다. 형식 {"unsupported": [{"sentence": "답의 문장 그대로", "why": "한 문장"}], '
    '"left": [{"sentence": "답의 문장 그대로", "why": "한 문장"}]}. ',
)
_LEFT_ONLY_PROMPT = (
    "아래 [답] 은 한 봇이 소유자의 실행 지시에 게시한 답이다.\n" + _LEFT_QUESTION
    + 'JSON 한 개만 답한다. 형식 {"left": [{"sentence": "답의 문장 그대로", "why": "한 문장"}]}. 없으면 빈 배열.\n\n'
)


class ModelClaimVerifier:
    """A `ClaimVerifier` backed by a separate model reading the evidence.

    Runs a nested `claude -p` with no tools, no MCP servers and no setting
    sources (so no hooks recurse). Any failure — missing CLI, timeout, no
    JSON — returns no findings and leaves the reason in `status`: the turn
    is let through and the failure recorded, never silently downgraded to
    the number heuristic. `runner` is injectable for tests.
    """

    def __init__(
        self,
        *,
        model: str = VERIFY_DEFAULT_MODEL,
        timeout: float = VERIFY_TIMEOUT,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        executable: str | None = None,
        env: Mapping[str, str] | None = None,
        ask_left: bool = False,
        left_only: bool = False,
    ) -> None:
        self.model = model
        self.timeout = timeout
        self._runner = runner or _run_killable
        self._executable = executable
        self._env = dict(os.environ if env is None else env)
        self.status = "not_run"
        #: Seconds the nested claude call took, so a slow Stop hook can be
        #: split into the model call and everything else.
        self.elapsed: float | None = None
        #: `ask_left`: the same call also returns work left open (`left`).
        #: `left_only`: only that question, no evidence (the detached judge).
        self.ask_left = ask_left or left_only
        self.left_only = left_only
        self.left: list[str] = []

    def __call__(self, answer: str, evidence: str) -> list[str]:
        if self._env.get(VERIFY_NESTED_ENV):
            self.status = "skip_nested"
            return []
        exe = self._executable or shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
        if self.left_only:
            prompt = _LEFT_ONLY_PROMPT + "[답]\n" + (answer or "")
        else:
            head = _VERIFY_PROMPT_WITH_LEFT if self.ask_left else _VERIFY_PROMPT
            prompt = head + "[근거]\n" + evidence + "\n\n[답]\n" + (answer or "")
        started = time.monotonic()
        try:
            proc = self._runner(
                [exe, "-p", "--model", self.model, "--tools", "", "--strict-mcp-config",
                 "--mcp-config", '{"mcpServers":{}}', "--setting-sources", ""],
                input=prompt, capture_output=True, text=True, timeout=self.timeout,
                env={**self._env, **ONE_SHOT_JUDGE_ENV, VERIFY_NESTED_ENV: "1"},
            )
        except Exception as exc:  # noqa: BLE001 - a failed check never blocks
            self.status = "error:" + type(exc).__name__
            self.elapsed = round(time.monotonic() - started, 1)
            return []
        self.elapsed = round(time.monotonic() - started, 1)
        out = proc.stdout or ""
        start, end = out.find("{"), out.rfind("}")
        if start < 0 or end <= start:
            self.status = "error:no_json"
            return []
        try:
            data = json.loads(out[start : end + 1])
            items = data.get("unsupported") or []
            left = data.get("left") or [] if self.ask_left else []
        except (ValueError, AttributeError):
            self.status = "error:bad_json"
            return []
        found = [
            f"{(x.get('sentence') or '')[:160]} ({(x.get('why') or '')[:80]})"
            for x in items
            if isinstance(x, dict) and (x.get("sentence") or "").strip()
        ]
        self.left = [
            (x.get("sentence") or "").strip()[:160]
            for x in left
            if isinstance(x, dict) and (x.get("sentence") or "").strip()
        ][:3]
        self.status = "ok"
        return found[:3]


def _run_killable(
    cmd: Sequence[str], *,
    input: str | None,  # noqa: A002 - subprocess.run's name
    capture_output: bool, text: bool, timeout: float | None,
    env: Mapping[str, str] | None,
) -> subprocess.CompletedProcess[str]:
    """subprocess.run that kills the whole process group on timeout.

    subprocess.run kills only the direct child and leaves claude's own
    children running, which keeps the hook waiting past the timeout.
    """
    del capture_output  # always captured
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=text, env=env, start_new_session=True)
    try:
        out, err = proc.communicate(input=input, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.communicate(timeout=5)
        except Exception:  # noqa: BLE001 - already timed out; just stop waiting
            pass
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def resolve_verify_settings(env: Mapping[str, str]) -> tuple[bool, str]:
    """(model verify enabled, model name) from env. On unless
    SCA_FINISH_VERIFY is 0/false/off — an engine default, not a profile
    opt-in. Model from SCA_FINISH_VERIFY_MODEL, default sonnet."""
    flag = (env.get("SCA_FINISH_VERIFY") or "").strip().lower()
    enabled = flag not in {"0", "false", "off", "no"}
    model = (env.get("SCA_FINISH_VERIFY_MODEL") or "").strip() or VERIFY_DEFAULT_MODEL
    return enabled, model


def resolve_verify_max_blocks(env: Mapping[str, str]) -> int:
    """The verify block cap from SCA_FINISH_VERIFY_MAX_BLOCKS, or
    VERIFY_HARD_MAX_BLOCKS when unset or not a non-negative integer."""
    raw = (env.get(VERIFY_MAX_BLOCKS_ENV) or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return VERIFY_HARD_MAX_BLOCKS
    return value if value >= 0 else VERIFY_HARD_MAX_BLOCKS


def read_knowledge_file(env: Mapping[str, str], *, limit: int = 4 * VERIFY_KNOWLEDGE_CHARS) -> str:
    """This turn's loaded knowledge text from the file KNOWLEDGE_FILE_ENV
    names, or "" when unset or unreadable. A missing file only means the
    check runs without knowledge, as it did before."""
    path = (env.get(KNOWLEDGE_FILE_ENV) or "").strip()
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read(limit)
    except (OSError, UnicodeDecodeError):
        return ""


def unsupported_claims(turn: Turn, *, verifier: ClaimVerifier = heuristic_claim_verifier) -> list[str]:
    """Sentences in the answer that read as fact claims but aren't backed
    by this turn's own tool results, the user prompt or the knowledge files
    this turn's system prompt carried (`Turn.knowledge`). Empty when the
    answer is too short to bother checking (`needs_verification`)."""
    if not needs_verification(turn.answer):
        return []
    return list(verifier(turn.answer, _turn_evidence(turn)))


def _advisor_skipped_check(turn: Turn) -> str | None:
    hint = turn.advisor_model_hint
    skipped = advisor_skipped(turn, advisor_model_hint=hint) if hint else advisor_skipped(turn)
    return "결정 요청인데 조언자 호출이 없다" if skipped else None


def _unsupported_claims_check(turn: Turn) -> str | None:
    claims = unsupported_claims(turn)
    return " | ".join(claims) if claims else None


def _offer_guidance(hit: str) -> str:
    return (
        f'답이 "{hit}" 로 끝난다. 조회, 분석, 로그 확인처럼 되돌릴 수 있는 다음 단계를 사람에게 넘기지 않는다. '
        "그 단계를 지금 실행한다. 결과를 반영해 답을 처음부터 다시 쓰고 제안 문장은 뺀다. 삭제, 발송, 운영 반영처럼 "
        "승인이 필요한 일이면 그 사실만 남기고 [[ASK]] 를 붙인다."
    )


def _deferred_guidance(hit: str) -> str:
    return (
        f'답이 "{hit}" 로 확인이나 다음 단계를 사람에게 미뤘다. 스레드의 최종 목표를 기준으로, 목표에 필요한 '
        "확인과 실행은 이번 턴에 직접 한다. 조회, 확인, 검증은 승인이 필요한 일이 아니다. 지금 도구로 실행하고 "
        "그 결과로 답을 처음부터 다시 쓴다. 미룬 문장과 묻는 문장은 뺀다. 한 경로가 막히면 다른 도구, 명령, "
        "출처로 다시 시도하고, 모든 경로가 막힌 것만 시도한 경로와 오류를 적는다. 삭제, 외부 발송, 비용, "
        "운영 변경, 명시 승인 단계만 그 사실과 이유를 적고 [[ASK]] 를 붙여 기다린다."
    )


def _retired_name_guidance(hit: str) -> str:
    return (
        f'답에 폐기된 봇 이름 "{hit}" 을 썼다. 이번 요청은 그 봇을 묻지 않았다. '
        "그 이름이 든 문장, 불릿, 절을 빼고 답을 다시 쓴다. 상태 점검, 이력, 비교로도 넣지 않는다."
    )


def _position_ref_guidance(hit: str) -> str:
    return (
        f'답이 위치 번호 "{hit}" 로 대상을 가리켰다. 읽는 사람은 그 파일을 열 수 없어 몇 행, 몇 번, 항목 코드로는 '
        "무엇인지 모른다. 위치 번호를 빼고 대상 문구를 따옴표로 그대로 인용하고, 바꿀 내용은 '현재 → 수정안' 으로 "
        "함께 쓴다. 이 턴 도구로 직접 고칠 수 있는 것이면 묻지 말고 고친 뒤 결과를 보고한다."
    )


def _fix_unverified_guidance(hit: str) -> str:
    kind = hit.split(":", 1)[0]
    why = {
        "doc_only": "고친 것이 지침·지식·메모리 파일뿐이다. 지침은 실행을 막는 장치가 아니다",
        "no_recheck": "마지막 수정 뒤에 다시 실행한 확인 호출이 없다",
        "target_miss": f"요청에 적힌 실패 대상 {hit.split(':', 1)[-1]} 을 수정 뒤 호출에 넣어 재현하지 않았다",
        "target_bypass": f"실패 대상 {hit.split(':', 1)[-1]} 을 우회 옵션(-F, -i, -S, -o IdentityFile)을 붙여서만 "
                         "다시 돌렸다. 원래 형태는 여전히 실패할 수 있다",
    }.get(kind, hit)
    return (
        f"답이 해결·재발방지를 주장하지만 {why}. 처음 실패한 호출을 그 형태 그대로(같은 대상, 같은 명령, "
        "우회 옵션 없이) 고친 뒤 다시 실행하고, 결과가 바뀌었는지로 판정한다. 실행 장치(코드, 설정, 훅, 래퍼)가 "
        "없으면 재발방지라고 쓰지 않고 지침을 추가했다고 쓴다. 재실행이 실패하면 해결로 쓰지 않는다."
    )


def _named_turn_guidance(hit: str) -> str:
    return (
        f'답에 "{hit}" 처럼 턴의 주체를 사람 이름으로 특정했다. 턴은 역할로 쓴다. '
        "오너가 말한 턴은 오너 턴, 그 밖의 사람은 요청자 턴이나 다른 사람 턴으로 고쳐 답을 다시 쓴다."
    )


def _handoff_guidance(hit: str) -> str:
    return (
        f'답에 "{hit}" 처럼 권한 밖이라며 요청자에게 다른 사람을 부르라고 넘겼다. '
        "이번 턴에 열려 있는 다른 조회 경로를 먼저 실행해 대체 경로로 어디까지 확인했는지 수치로 남긴다. "
        "그래도 남는 일만 담당자를 부르는 한 문장으로 쓴다."
    )


def _left_pending_guidance(hit: str) -> str:
    return (
        f'답이 "{hit}" 로 일을 남기거나 되돌릴 수 있는 결정을 소유자에게 넘겼다. 남은 일은 지금 처리하고 '
        "결정은 봇이 판단해 실행한 뒤, 그 결과로 답을 다시 쓴다. 삭제, 외부 발송, 비용, 운영 반영처럼 "
        "승인이 필요한 것만 이유와 함께 남기고 [[ASK]] 를 붙인다."
    )


def _ledger_unworked_guidance(hit: str) -> str:
    return (
        f"직전 답이 남긴 일({hit})을 이번 턴에 하나도 처리하지 않고 끝내려 했다. 규칙이나 메모만 적는 것은 "
        "처리가 아니다. 남은 일을 지금 실행하고 결과로 답을 다시 쓴다. 소유자가 이번 메시지로 다른 것을 "
        "물었으면 남은 일로 돌아가지 말고 그 질문에 답한다. 중단을 지시했으면 그 사실을 한 줄로 적고, "
        "승인이 필요한 항목은 이유와 함께 [[ASK]] 로 남긴다."
    )


def _gave_up_guidance(hit: str) -> str:
    return (
        f'"{hit}" 로 조회 실패를 답에 썼는데 같은 대상을 다시 조회하지 않았다. '
        "필드나 도구를 바꿔 같은 턴에 다시 조회하고, 확인된 값으로 답을 다시 쓴다."
    )


def _stopped_unfinished_guidance(hit: str) -> str:
    return (
        f'"{hit}" 로 실행 지시를 끝내려 했다. 인증 문제인지 권한 문제인지 실제 호출로 가르고, '
        "봇이 가진 다른 경로(다른 계정·프로파일, 저장소, 스킬, 지식 파일의 절차)를 찾아 같은 턴에 끝낸다. "
        "소유자에게 비밀번호 등록이나 화면 조작을 넘기지 않는다. "
        "사람만 할 수 있는 판단이면 이유와 함께 [[ASK]] 로 묻는다."
    )


def _redundant_approval_guidance(hit: str) -> str:
    return (
        f'답이 "{hit}" 로 이미 승인된 실행을 다시 승인 요청으로 바꿨다. '
        "현재 요청의 실행 지시나 짧은 승인 응답을 승인으로 사용해 작업을 즉시 이어간다. "
        "사람만 할 수 있는 본인 인증이 남았으면 실행 승인 대신 필요한 인증 동작만 정확히 요청한다."
    )


def _unable_unlooked_guidance(hit: str) -> str:
    return (
        f'"{hit}" 로 볼 수 없다, 알 수 없다고 답했는데 이번 턴에 도구를 한 번도 부르지 않았다. '
        "그 대상을 열 수 있는 경로(슬랙 API, 파일 내려받기 후 Read, 조회 도구)로 같은 턴에 실제로 조회하고, "
        "조회한 결과로 답을 다시 쓴다. 실제로 막히면 그 호출의 오류 문구를 그대로 적는다."
    )


def _not_opened_guidance(hit: str) -> str:
    return (
        f'"{hit}" 로 열람을 생략했다고 답에 썼다. 열 수 있는 문서, 스레드, 첨부는 같은 턴에 열어 본문으로 판정한다. '
        "열람을 생략했다는 문장은 답에 남기지 않는다."
    )


def _absence_unopened_guidance(hit: str) -> str:
    return (
        f'"{hit}" 로 부재 결론을 냈는데, 사람이 새로 준비됐다고 한 산출물을 이번 턴에 하나도 열지 않았다. '
        "그 위치를 목록 조회해 전부 연 뒤 답을 다시 쓴다."
    )


def _denied_unretried_guidance(hit: str) -> str:
    return (
        f'"{hit}" 조회가 거부된 뒤 다른 방식으로 다시 부르지 않았다. 같은 대상을 다른 경로로 같은 턴에 다시 조회한다.'
    )


def _advisor_skipped_guidance(_hit: str) -> str:
    return (
        "결정을 구하는 답인데 이번 턴에 조언자를 부르지 않았다. 조언자를 부른 뒤 그 결과를 반영해 답을 다시 쓴다."
    )


def _code_first_guidance(hit: str) -> str:
    return (
        "이 채널은 코드 우선 채널이다. 문서(노션 등)를 근거로 답하기 전에 현재 적용된 코드를 직접 조회해 "
        f"확인한다. 부족한 점 : {hit}. 답은 코드가 1차 근거이고 문서는 대조용이다. 확인한 코드 파일과 "
        "줄을 소스 저장소 링크로 달고, 첫 문단은 코드로 확인한 사실로 연다. 문서와 코드가 다르면 그 차이를 "
        "함께 적는다."
    )


def _verify_guidance(hit: str) -> str:
    return (
        f"다음 문장은 이번 턴 조회 결과와 지식 파일에 근거가 없다 : {hit}. "
        "질문의 답을 이루는 사실 문장이면 같은 턴에 원본 메시지, 코드, 데이터, 로그로 직접 조회해 확정한다. "
        "질문에 필요 없는 해석이나 부연만 지운다. 답의 핵심 주장을 지워 검수를 넘기지 않는다. "
        "조회가 막힌 사실 문장은 먼저 다른 도구나 명령으로 다시 조회하고, 모든 경로가 막힌 뒤에만 답에서 뺀다. 다른 추측으로 바꾸어 남기지 않는다. "
        "지워도 된다는 것은 근거 없는 사실 단정을 남겨도 된다는 뜻이 아니다. 남기는 사실 문장은 모두 "
        "이번 턴 조회 결과나 지식 파일에 근거가 있어야 한다. "
        "다시 쓸 때 질문에 필요 없는 새 해석 문장을 덧붙이지 않는다. 다시 쓴 답도 같은 검수를 다시 받는다. "
        "이 차단으로 막힌 초안은 게시되지 않았다. 다시 쓴 답에서 그 초안을 앞선 답으로 가리키거나 정정하지 않는다."
    )


#: `Turn -> detail string or None`. `None` means this rule found nothing.
JudgmentCheck = Callable[[Turn], str | None]
#: `detail string -> guidance text shown to the model`.
JudgmentGuidance = Callable[[str], str]


@dataclass(frozen=True)
class _JudgmentRule:
    name: str
    check: JudgmentCheck
    guidance: JudgmentGuidance


class JudgmentRegistry:
    """Open set of Stop-hook judgments, keyed by name.

    Same registration shape as `engine.environment.EngineEnvironmentPolicyRegistry`:
    a profile plugin adds a domain rule with `registry.register(...)` rather
    than this module growing an organization's regexes.
    """

    def __init__(self) -> None:
        self._rules: dict[str, _JudgmentRule] = {}

    def register(self, name: str, check: JudgmentCheck, guidance: JudgmentGuidance) -> None:
        """Registers (or overwrites) a judgment under `name`."""
        self._rules[name] = _JudgmentRule(name=name, check=check, guidance=guidance)

    def unregister(self, name: str) -> None:
        """No-op if `name` isn't registered. Tests that mutate a shared
        registry must call this in a `finally` block so one test's
        registration can't leak into the next."""
        self._rules.pop(name, None)

    def names(self) -> list[str]:
        return sorted(self._rules)

    def evaluate(self, turn: Turn, *, skip: Sequence[str] = ()) -> list[Finding]:
        findings = []
        for rule in self._rules.values():
            if rule.name in skip:
                continue
            hit = rule.check(turn)
            if hit:
                findings.append(Finding(name=rule.name, detail=hit, guidance=rule.guidance(hit)))
        return findings


_CC_WHY_LINE_RE = re.compile(r"^-\s*(왜|why)\b", re.I)
_CC_HEDGE_RE = re.compile(
    r"(못했|하지 못|확인되지 않|확인 못|알 수 없|모르겠|모르는 상태|추정|가설|가능성이\s*(커|크|높|있)"
    r"|로 보여요|로 보입니다|로 봐요|로 봄|것 같|듯해|듯합|아닐까|미확인|여지가|배제할 수 없|단정할 수 없|단정하기 어렵)"
)
_CC_UNVERIFIED_HEAD_RE = re.compile(r"^#+\s*[^\n]*(확인하지 못|미확인|확인 못|모르는 것)", re.M)
_CC_NUM_RE = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")
_CC_DATE_LIKE_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}|\d{1,2}:\d{2}|\d{1,2}-\d{1,2}\s*시|\d+\s*why", re.I
)
_CC_IDENT_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[_.\-][A-Za-z0-9]+)+")
#: 바이트→MB·GB, 천 단위, 비율→%.
_CC_SCALES = (1, 1000, 1024, 1024**2, 1024**3, 1000**2, 1000**3, 0.01)
#: "k8s 이벤트로 확인 필요" 처럼 사람 지목 없이 넘긴 검증 항목. 사람이나 팀이
#: 할 일("서비스개발1팀 확인 대상")은 넘겨도 된다.
_CC_DEFERRED_RE = re.compile(r"(확인|비교|조회|대조|측정)\s?필요")
_CC_OWNER_RE = re.compile(r"(님|팀|담당)")


_CC_SECONDARY_TOOLS = ("mcp__slack__", "ToolSearch", "Skill", "mcp__notion__notion-search")


def _cc_is_primary(name: str) -> bool:
    return not name.startswith(_CC_SECONDARY_TOOLS)


def _cc_tool_numbers(turn: Turn) -> set[float]:
    out: set[float] = set()
    for call in turn.tool_calls:
        for n in _CC_NUM_RE.findall(call.result or ""):
            try:
                out.add(float(n.replace(",", "")))
            except ValueError:
                pass
    return out


def _cc_grounded(text: str, nums: set[float]) -> bool:
    """True if any number in text matches a tool-result number, allowing
    unit scaling and rounding. Single-digit integers don't count."""
    for n in _CC_NUM_RE.findall(_CC_DATE_LIKE_RE.sub(" ", text)):
        raw = n.replace(",", "")
        if len(raw) < 2 and "." not in raw:
            continue
        x = float(raw)
        if "." in raw:
            tol = 10 ** -len(raw.split(".")[1])
        elif raw.endswith("0"):
            tol = max(1.0, 0.03 * x)
        else:
            tol = 1.0
        if any(abs(t / s - x) <= tol for t in nums for s in _CC_SCALES):
            return True
    return False


def _cc_why_blocks(answer: str) -> list[str]:
    blocks: list[list[str]] = []
    cur: list[str] | None = None
    for line in answer.splitlines():
        if _CC_WHY_LINE_RE.match(line):
            if cur:
                blocks.append(cur)
            cur = [line]
        elif cur is not None and (line.startswith("#") or line.startswith("- ")):
            blocks.append(cur)
            cur = None
        elif cur is not None:
            cur.append(line)
    if cur:
        blocks.append(cur)
    return ["\n".join(b) for b in blocks]


def _cc_refute_block(answer: str) -> str | None:
    lines = answer.splitlines()
    for i, line in enumerate(lines):
        if "반증" in line and not line.startswith("#"):
            out = [line]
            for nxt in lines[i + 1 :]:
                if nxt.startswith(("  ", "\t")):
                    out.append(nxt)
                else:
                    break
            return "\n".join(out)
    return None


def causal_chain(turn: Turn) -> str | None:
    """Problems of a '- 왜' chain answer, joined; None if not a chain or clean."""
    answer = turn.answer
    if not answer or "[[침묵]]" in answer:
        return None
    body = _QUOTED.sub("", answer)
    blocks = _cc_why_blocks(body)
    if len(blocks) < 2:
        return None
    nums = _cc_tool_numbers(turn)
    corpus = "\n".join(call.result or "" for call in turn.tool_calls)
    probs: list[str] = []
    # A chain built only on Slack reports is someone else's analysis copied over.
    if not any(_cc_is_primary(call.name) for call in turn.tool_calls):
        probs.append("원천 조회 0회. 슬랙 보고만 읽고 사슬을 세움")
    for b in blocks:
        head = b.splitlines()[0].strip()[:40]
        h = _CC_HEDGE_RE.search(b)
        if h:
            probs.append(f'단계 "{head}" 에 추정 표현 "{h.group(0)}"')
        if not _cc_grounded(b, nums) and not any(
            len(t) >= 8 and t in corpus for t in _CC_IDENT_RE.findall(b)
        ):
            probs.append(f'단계 "{head}" 에 이번 턴 도구 결과로 뒷받침되는 수치나 식별자가 없음')
    rb = _cc_refute_block(body)
    if rb is None:
        probs.append("반증 확인 줄이 없음")
    else:
        if not _cc_grounded(rb, nums):
            probs.append("반증 줄에 도구 결과 수치가 없음")
        # 반증 줄에서 "가설은 깨짐" 은 정상 서술이라 가설 단어만 빼고 본다
        h = _CC_HEDGE_RE.search(rb.replace("가설", ""))
        if h:
            probs.append(f'반증 줄에 추정 표현 "{h.group(0)}"')
    u = _CC_UNVERIFIED_HEAD_RE.search(body)
    if u:
        probs.append(f'미확인 섹션 제목 "{u.group(0).strip()}"')
    for line in body.splitlines():
        if _CC_DEFERRED_RE.search(line) and not _CC_OWNER_RE.search(line):
            probs.append(f'직접 할 수 있는 검증을 넘김 "{line.strip()[:60]}"')
    return "; ".join(probs) if probs else None


def _causal_chain_guidance(hit: str) -> str:
    return (
        "인과 사슬 답에 결함이 있다 : " + hit + ". "
        "각 단계는 이번 턴 도구 결과의 수치로 뒷받침한다. 다른 사람의 슬랙 보고를 옮긴 것은 근거가 아니다. "
        "원천(k8s 이벤트, 로그, 지표, 코드, DB)을 이번 턴에 조회해 확정하고, '확인 필요' 로 남긴 항목은 지금 조회한다. "
        "조회 수단이 정말 없는 것만 사슬에서 빼고 '누가 무엇을 실행' 한 줄로 남긴다. "
        "'- 반증 확인' 줄에 반대 가설을 깨는 수치를 쓴다. 반증에서 인과가 깨지면 사슬과 결론을 고친다."
    )


def _build_common_registry() -> JudgmentRegistry:
    common = JudgmentRegistry()
    common.register("gave_up", gave_up, _gave_up_guidance)
    common.register("not_opened", not_opened, _not_opened_guidance)
    common.register("unable_unlooked", unable_unlooked, _unable_unlooked_guidance)
    common.register("stopped_unfinished", stopped_unfinished, _stopped_unfinished_guidance)
    common.register("redundant_approval", redundant_approval, _redundant_approval_guidance)
    common.register("absence_unopened", absence_unopened, _absence_unopened_guidance)
    common.register("offer", offer, _offer_guidance)
    common.register("deferred", deferred, _deferred_guidance)
    common.register("handoff", handoff, _handoff_guidance)
    common.register("left_pending", left_pending, _left_pending_guidance)
    common.register("ledger_unworked", ledger_unworked, _ledger_unworked_guidance)
    common.register("denied_unretried", denied_unretried, _denied_unretried_guidance)
    common.register("advisor_skipped", _advisor_skipped_check, _advisor_skipped_guidance)
    common.register("code_first", code_first_doc_only, _code_first_guidance)
    common.register("named_turn", named_turn, _named_turn_guidance)
    common.register("retired_name", retired_name, _retired_name_guidance)
    common.register("position_ref", position_ref, _position_ref_guidance)
    common.register("fix_unverified", fix_unverified, _fix_unverified_guidance)
    common.register("verify", _unsupported_claims_check, _verify_guidance)
    common.register("causal_chain", causal_chain, _causal_chain_guidance)
    return common


#: This module's default registry — the common judgments, built in. A profile
#: plugin extends it via `default_registry.register(name, check, guidance)`
#: instead of editing this module.
default_registry = _build_common_registry()


@dataclass(frozen=True)
class StopDecision:
    action: str  # "block" | "allow" | "release"
    findings: tuple[Finding, ...] = ()

    def to_hook_json(self) -> dict[str, str]:
        """Claude Code's Stop hook protocol: `{"decision": "block", "reason":
        ...}` blocks the stop; anything else is silence — printing `{}` (or
        nothing) lets the turn end."""
        if self.action != "block":
            return {}
        reason = " / ".join(f.guidance for f in self.findings)
        reason += ". 답 끝의 표식과 WATCH 판정 줄은 그대로 둔다."
        return {"decision": "block", "reason": reason}


def time_left(
    env: Mapping[str, str],
    *,
    now_monotonic: float | None = None,
    now_wall: float | None = None,
) -> float | None:
    """Seconds left in the turn, from whichever deadline env var the
    engine passed down. Reads the caller-supplied `env` mapping, not
    `os.environ` directly — same reason engine/environment.py's policies
    read `source_env` instead: keeps this a pure, clock-independent
    function a test can call directly."""
    try:
        mono_deadline = float(env.get("TURN_DEADLINE_MONO") or 0)
        wall_deadline = float(env.get("TURN_DEADLINE") or 0)
    except ValueError:
        return None
    if mono_deadline:
        return mono_deadline - (time.monotonic() if now_monotonic is None else now_monotonic)
    if wall_deadline:
        return wall_deadline - (time.time() if now_wall is None else now_wall)
    return None


def resolve_advisor_channel(env: Mapping[str, str]) -> bool:
    """Whether the channel this turn posts to is one that requires an
    advisor call before a decision ships, from env the engine stamped.

    The deployment puts the current channel in `POST_CHANNEL` and the set of
    advisor channels in `ADVISOR_CHANNELS` (comma- or whitespace-separated
    channel IDs). *Which* channels those are is organization config, so this
    module only reads the resolved names — the same split of concerns
    `time_left` keeps with the deadline the engine stamped. False when
    either var is empty, so a deployment that configures neither simply
    never trips the `advisor_skipped` judgment. Reads the caller-supplied
    `env` mapping, not `os.environ`, so a test can call it directly."""
    active = (env.get("ADVISOR_ACTIVE") or "").strip()
    if active:
        # The engine worked out the whole judgment for this turn; the channel
        # list below only serves an env that predates ADVISOR_ACTIVE.
        return active == "1"
    current = (env.get("POST_CHANNEL") or "").strip()
    if not current:
        return False
    configured = {c for c in re.split(r"[,\s]+", env.get("ADVISOR_CHANNELS") or "") if c}
    return current in configured


def resolve_advisor_model_hint(env: Mapping[str, str]) -> str:
    """The advisor model name the engine stamped in `ADVISOR_MODEL`, or ""."""
    return (env.get("ADVISOR_MODEL") or "").strip()


def resolve_code_first_channel(env: Mapping[str, str]) -> bool:
    """Whether the channel this turn posts to requires a code lookup before a
    doc-based answer ships, from env the engine stamped.

    The deployment puts the current channel in `POST_CHANNEL` and the set of
    code-first channels in `CODE_FIRST_CHANNELS` (comma- or whitespace-separated
    channel IDs). *Which* channels those are is organization config, so this
    module only reads the resolved names — the same split `resolve_advisor_channel`
    keeps. False when either var is empty, so a deployment that configures
    neither never trips the `code_first` judgment. Reads the caller-supplied
    `env` mapping, not `os.environ`, so a test can call it directly."""
    current = (env.get("POST_CHANNEL") or "").strip()
    if not current:
        return False
    configured = {c for c in re.split(r"[,\s]+", env.get("CODE_FIRST_CHANNELS") or "") if c}
    return current in configured


def resolve_owner_turn(env: Mapping[str, str]) -> bool:
    """Whether this request has the configured owner's execution authority."""
    return (env.get("TURN_TIER") or "").strip() in {"owner", "owner_trusted"}


def _drop_spent_gave_up(findings: tuple[Finding, ...], block_count: int) -> tuple[Finding, ...]:
    """gave_up blocks once; after that it is dropped before the verify gate,
    so the rewrite still gets the model verify instead of skipping it."""
    if block_count >= GAVE_UP_MAX_BLOCKS:
        return tuple(f for f in findings if f.name not in _ONCE_ONLY)
    return findings


#: Judgments that block a turn at most once (GAVE_UP_MAX_BLOCKS).
_ONCE_ONLY = frozenset({"gave_up", "ledger_unworked"})


def decide(
    turn: Turn,
    *,
    registry: JudgmentRegistry | None = None,
    block_count: int = 0,
    max_blocks: int = 2,
    seconds_left: float | None = None,
    release_sec: int = 240,
    claim_verifier: ClaimVerifier | None = None,
    prior_flagged: frozenset[str] = frozenset(),
    verify_hard_max_blocks: int = VERIFY_HARD_MAX_BLOCKS,
    prior_drafts: Sequence[str] = (),
    verify_block_count: int | None = None,
) -> StopDecision:
    """The Stop-hook decision for one turn.

    `block_count` is how many times this same turn has already been
    blocked, and `seconds_left` how much turn budget remains (see
    `time_left`) — both plain arguments rather than this function reading
    a counter file or `os.environ` itself, so it stays a pure function a
    test can call directly. Persisting `block_count` across hook
    invocations (each Stop event is a fresh process) is the wiring
    layer's job; see this module's docstring.

    A transcript-less turn (`has_transcript=False`) always allows: there's
    no evidence to judge, and judging anyway would block every such turn,
    including ones that did the work.

    `verify_hard_max_blocks` is the most times the model verify may block
    one turn (resolve_verify_max_blocks reads the env override).

    `prior_drafts` are the answers this turn already had blocked. Past
    VERIFY_MAX_BLOCKS the check blocks only on sentences that are not in any
    of them (`carried_over`).

    `verify_block_count` is how many of those blocks the model verify made.
    The verify caps count only these, so a block from another judgment cannot
    spend the turn's verify slot and let the rewrite ship an unchecked claim.
    None means every prior block was a verify block.
    """
    if verify_block_count is None:
        verify_block_count = block_count
    if not turn.has_transcript:
        return StopDecision(action="allow")
    active_registry = default_registry if registry is None else registry
    if claim_verifier is None:
        findings = _drop_spent_gave_up(tuple(active_registry.evaluate(turn)), block_count)
    else:
        findings = _drop_spent_gave_up(
            tuple(active_registry.evaluate(turn, skip=("verify",))), block_count
        )
        # Model verify runs only when nothing cheaper already flagged the turn,
        # and never so close to the deadline that the rewrite can't land.
        budget_ok = seconds_left is None or seconds_left > release_sec + VERIFY_TIMEOUT
        if not findings and budget_ok and verify_block_count < verify_hard_max_blocks:
            claims = unsupported_claims(turn, verifier=claim_verifier)
            if verify_block_count >= VERIFY_MAX_BLOCKS:
                claims = [
                    c for c in claims
                    if claim_key(c) not in prior_flagged and not carried_over(c, prior_drafts)
                ]
            if claims:
                hit = " | ".join(claims)
                findings = (Finding(name="verify", detail=hit, guidance=_verify_guidance(hit)),)
            left = list(getattr(claim_verifier, "left", None) or [])
            # The model flags owner answers often enough that this blocks a turn
            # once only; the ledger carries what is left.
            if left and block_count == 0 and turn.is_owner_turn and not _ledger.has_ask(turn.answer):
                hit = " | ".join(left)
                findings = (*findings, Finding(name="left_model", detail=hit, guidance=_left_pending_guidance(hit)))
    if not findings:
        return StopDecision(action="allow")
    if seconds_left is not None and seconds_left < release_sec:
        return StopDecision(action="release", findings=findings)
    only_verify = all(f.name == "verify" for f in findings)
    if block_count >= max_blocks and not (only_verify and verify_block_count < verify_hard_max_blocks):
        return StopDecision(action="release", findings=findings)
    return StopDecision(action="block", findings=findings)


def claim_key(finding_text: str) -> str:
    """The flagged sentence of one verify finding ("sentence (why)"),
    whitespace-normalized, so a later block can tell a claim it already
    flagged from a new one."""
    text = finding_text or ""
    cut = text.rfind(" (")
    sentence = text[:cut] if cut > 0 else text
    return " ".join(sentence.split())[:160]


def draft_key(text: str) -> str:
    """An answer with all whitespace and markdown emphasis removed, so a
    sentence can be looked up in it however the rewrite re-wrapped it."""
    return re.sub(r"[\s*_`>]+", "", text or "")


#: Shortest flagged-sentence key `carried_over` looks up. Shorter ones
#: ("0", a bare date) match almost any draft.
_CARRY_MIN_CHARS = 8


def carried_over(finding_text: str, prior_drafts: Sequence[str]) -> bool:
    """Whether the sentence a verify finding flagged was already in an
    answer blocked earlier in this turn (`prior_drafts` hold draft_key
    forms). A rewrite that keeps an earlier sentence is not re-blocked for
    it: that sentence already had one check and one chance to be fixed."""
    key = draft_key(claim_key(finding_text).lstrip("-• "))
    if len(key) < _CARRY_MIN_CHARS:
        return False
    return any(key in draft for draft in prior_drafts)


def verify_claim_keys(decision: StopDecision) -> set[str]:
    """claim_key of every sentence a verify finding in `decision` flagged."""
    keys: set[str] = set()
    for f in decision.findings:
        if f.name == "verify":
            keys |= {claim_key(part) for part in f.detail.split(" | ") if part.strip()}
    return keys


#: Switch set by the pipeline only with plan_intake on (core/pipeline._plan_gate_env).
PLAN_CHECK_ENV = "SCA_PLAN_INTAKE_CHECK"
PLAN_CHECK_MAX_BLOCKS_ENV = "SCA_PLAN_CHECK_MAX_BLOCKS"
#: Own cap, never shared with verify's: a shared cap leaves no recheck after the
#: block, so a check that went from unmet to met would never be seen.
PLAN_CHECK_MAX_BLOCKS = 1
PLAN_CHECK_TIMEOUT = 90
VERDICT_MET, VERDICT_UNMET, VERDICT_UNKNOWN = "충족", "미충족", "확인불가"

_PLAN_CHECK_PROMPT = (
    "아래 [확인 기준] 은 이 요청을 시작할 때 세운 계획이 답하기 전에 만족해야 한다고 적은 조건이다. "
    "[근거] 는 봇이 이번 턴에 실행한 조회 결과와 사용자 입력, [답] 은 게시하려는 답이다.\n"
    "기준마다 판정한다. 일반적인 답변 품질은 보지 않고 그 기준만 본다.\n"
    "- 충족: [근거] 나 [답] 으로 기준이 이루어졌음이 확인된다.\n"
    "- 미충족: 해야 할 일을 하지 않았거나 [근거] 가 기준과 어긋난다.\n"
    "- 확인불가: [근거] 만으로는 이루어졌는지 알 수 없다.\n"
    "기준이 요청에서 대상·값이 특정되었는지를 묻는데 요청에 그것이 없고, [답] 이 그 항목을 사용자에게 되묻는 답이면 "
    "그 기준은 충족이다(되묻는 것이 이 턴의 올바른 처리다). 되묻지 않고 추정으로 진행한 답은 이 예외가 아니다.\n"
    "basis 는 판정 근거 한 문장이다. marked_unconfirmed 는 [답] 이 그 기준을 미확인이라고 이미 밝혔을 때만 true 다.\n"
    "what 은 기준 문구를 그대로 쓴다.\n\n"
)
_PLAN_CHECK_SCHEMA = {
    "type": "object",
    "properties": {"results": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "what": {"type": "string"},
            "verdict": {"type": "string", "enum": [VERDICT_MET, VERDICT_UNMET, VERDICT_UNKNOWN]},
            "basis": {"type": "string"},
            "marked_unconfirmed": {"type": "boolean"},
        },
        "required": ["what", "verdict", "basis", "marked_unconfirmed"],
    }}},
    "required": ["results"],
}


def plan_check_enabled(env: Mapping[str, str]) -> bool:
    return (env.get(PLAN_CHECK_ENV) or "").strip() not in ("", "0")


def resolve_plan_check_max_blocks(env: Mapping[str, str]) -> int:
    try:
        value = int((env.get(PLAN_CHECK_MAX_BLOCKS_ENV) or "").strip())
    except ValueError:
        return PLAN_CHECK_MAX_BLOCKS
    return value if value >= 0 else PLAN_CHECK_MAX_BLOCKS


def plan_checks(plan: object) -> list[dict[str, str]]:
    """The non-empty `checks` of an ok plan record, as {what, how}."""
    if not isinstance(plan, Mapping) or plan.get("status") != "ok":
        return []
    found = []
    for item in intake_view(dict(plan)).checks or []:
        if isinstance(item, Mapping) and str(item.get("what") or "").strip():
            found.append({"what": str(item["what"]).strip(), "how": str(item.get("how") or "").strip()})
    return found


class PlanCheckJudge:
    """Judges each plan check against this turn's evidence with a separate
    nested tool-less claude call. Returns the per-check results, or None on
    any failure (reason in `status`); a failed judge never blocks."""

    def __init__(
        self,
        *,
        model: str = VERIFY_DEFAULT_MODEL,
        timeout: float = PLAN_CHECK_TIMEOUT,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        executable: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.model = model
        self.timeout = timeout
        self._runner = runner or _run_killable
        self._executable = executable
        self._env = dict(os.environ if env is None else env)
        self.status = "not_run"
        self.elapsed: float | None = None

    def __call__(self, checks: Sequence[Mapping[str, str]], answer: str, evidence: str) -> list[dict[str, Any]] | None:
        if self._env.get(VERIFY_NESTED_ENV):
            self.status = "skip_nested"
            return None
        exe = self._executable or shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
        listed = "\n".join(f"- {c['what']} (확인 방법: {c.get('how') or '없음'})" for c in checks)
        prompt = f"{_PLAN_CHECK_PROMPT}[확인 기준]\n{listed}\n\n[근거]\n{evidence}\n\n[답]\n{answer or ''}"
        started = time.monotonic()
        try:
            proc = self._runner(
                [exe, "-p", "--model", self.model, "--tools", "", "--strict-mcp-config",
                 "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "",
                 "--output-format", "json", "--json-schema", json.dumps(_PLAN_CHECK_SCHEMA)],
                input=prompt, capture_output=True, text=True, timeout=self.timeout,
                env={**self._env, **ONE_SHOT_JUDGE_ENV, VERIFY_NESTED_ENV: "1"},
            )
        except Exception as exc:  # noqa: BLE001 - a failed judge never blocks
            self.status = "error:" + type(exc).__name__
            self.elapsed = round(time.monotonic() - started, 1)
            return None
        self.elapsed = round(time.monotonic() - started, 1)
        out = proc.stdout or ""
        outer = result_event(out)
        if outer is None:
            self.status = "error:no_json" if "{" not in out else "error:bad_json"
            return None
        try:
            payload: Any = outer.get("structured_output") if "structured_output" in outer else outer
            items = payload["results"]
            if not isinstance(items, list):
                raise TypeError("results")
        except (ValueError, AttributeError, KeyError, TypeError):
            self.status = "error:bad_json"
            return None
        results = [
            {
                "what": str(x.get("what") or "").strip(),
                "verdict": x["verdict"],
                "basis": str(x.get("basis") or "")[:200],
                "marked_unconfirmed": bool(x.get("marked_unconfirmed")),
            }
            for x in items
            if isinstance(x, Mapping) and x.get("verdict") in (VERDICT_MET, VERDICT_UNMET, VERDICT_UNKNOWN)
            and str(x.get("what") or "").strip()
        ]
        self.status = "ok"
        return results


@dataclass(frozen=True)
class PlanCheckOutcome:
    reason: str | None
    keys: frozenset[str] = frozenset()


def plan_check_outcome(
    results: Sequence[Mapping[str, Any]], *, prior_keys: frozenset[str], block_count: int, cap: int,
) -> PlanCheckOutcome:
    """Block reason for unmet checks and for unknown ones the answer has not
    marked 미확인. Past the cap, or for a check text already blocked on, no
    block (repeat suppression is keyed by the check text)."""
    if block_count >= cap:
        return PlanCheckOutcome(None)
    unmet = [r["what"] for r in results if r["verdict"] == VERDICT_UNMET and r["what"] not in prior_keys]
    unknown = [
        r["what"] for r in results
        if r["verdict"] == VERDICT_UNKNOWN and not r.get("marked_unconfirmed") and r["what"] not in prior_keys
    ]
    if not (unmet or unknown):
        return PlanCheckOutcome(None)
    parts = []
    if unmet:
        parts.append("계획에서 정한 확인 기준을 아직 채우지 못했다: " + " / ".join(unmet) + ". 빠진 작업을 하고 답한다")
    if unknown:
        parts.append("이번 턴 결과로 확인되지 않은 기준은 답에 \"미확인\" 이라고 밝힌다: " + " / ".join(unknown))
    return PlanCheckOutcome("; ".join(parts), frozenset(unmet + unknown))


#: "" off, "record" judge in a detached process and only record, "block" judge
#: inline and block once. Set by the pipeline only with plan_intake on.
PLAN_OUTPUT_CHECK_ENV = "SCA_PLAN_OUTPUT_CHECK"
PLAN_OUTPUT_MODES = ("record", "block", "block_form")
#: Forms whose violation block_form blocks. A 문단 answer in the owner's bullet
#: style is not a fault, so it is left out.
FORM_BLOCK_FORMS = ("한두줄",)
OUTPUT_CHECK_DEFAULT_MODEL = "haiku"
OUTPUT_FORMS = ("한두줄", "문단", "목록", "표", "긴글")
OUTPUT_TAIL_NOTE = (
    "도구 결과가 기대 결과와 맞지 않으면 요청을 따른다. "
    "답 형태를 이 기준과 달리 쓴 사유는 답 본문에 적지 않는다"
)
_OUTPUT_LIST_LINE_RE = re.compile(r"^[ \t]*(?:[-*•]|\d+[.)])[ \t]+\S")
#: A numbered choice the user picks from. Two or more of them make the answer a
#: multiple-choice question, which must stay on separate lines.
_OUTPUT_CHOICE_LINE_RE = re.compile(r"^[ \t]*\d+[.)][ \t]+\S")
_OUTPUT_CHOICE_MIN = 2
_OUTPUT_FORM_MAX_LINES = {"한두줄": 2, "문단": 6}

_OUTPUT_CHECK_PROMPT = (
    "아래 [기대 결과] 는 이 요청을 시작할 때 세운 답의 형태와 담을 항목이고, [추정한 값] 은 사용자가 말하지 않아 "
    "계획이 가정한 값이다. [답] 은 게시하려는 답이다. 도구 결과는 보지 않고 [답] 만으로 판정한다.\n"
    "- missing_items: [기대 결과] 항목 중 [답] 에 없는 것(뜻이 같으면 있는 것이다)\n"
    "- unconfirmed_items: [답] 이 \"확인 못 함\"·\"미확인\"·\"모름\" 으로 남긴 값 중 조회하지 않았다고 적은 것"
    "(조회 안 함·열지 않음·이번 턴에 확인 안 함). [기대 결과] 항목이 아니어도 넣는다. 검색했지만 안 나왔다거나 "
    "외부 심사·가입·다음 턴 결과처럼 닿을 수 없는 이유를 적은 것은 넣지 않는다\n"
    "- extra: [기대 결과] 에 없는데 [답] 에 덧붙은 내용 한 줄 요약(최대 3개). 항목을 밝히는 데 쓴 근거 표시와 "
    "추정값 공개 문장은 덧붙임이 아니다\n"
    "- undisclosed: [추정한 값] 중 [답] 이 추정이라고 밝히지 않은 것의 이름. 값이 답에 기준·범위로 적혀 있으면 "
    "밝힌 것이다\n"
    "해당이 없으면 빈 배열이다.\n\n"
)
_OUTPUT_CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "missing_items": {"type": "array", "items": {"type": "string"}},
        "unconfirmed_items": {"type": "array", "items": {"type": "string"}},
        "extra": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "undisclosed": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["missing_items", "unconfirmed_items", "extra", "undisclosed"],
}
_OUTPUT_VERDICT_KEYS = ("missing_items", "unconfirmed_items", "extra", "undisclosed")


def plan_output_mode(env: Mapping[str, str]) -> str:
    value = (env.get(PLAN_OUTPUT_CHECK_ENV) or "").strip()
    return value if value in PLAN_OUTPUT_MODES else ""


def plan_output_spec(plan: object) -> dict[str, Any] | None:
    """{form, items, guesses} of an ok v2 plan, or None when this plan is not
    checked: v1 (no `output`), status not ok, or any input of kind ask."""
    if not isinstance(plan, Mapping) or plan.get("status") != "ok":
        return None
    output = plan.get("output")
    if not isinstance(output, Mapping) or output.get("form") not in OUTPUT_FORMS:
        return None
    inputs = [x for x in plan.get("inputs") or [] if isinstance(x, Mapping)]
    if any(x.get("kind") == "ask" for x in inputs):
        return None
    items = [str(x).strip() for x in output.get("items") or [] if str(x).strip()]
    guesses = [
        {"name": str(x.get("name") or "").strip(), "value": str(x.get("value") or "").strip()}
        for x in inputs if x.get("kind") == "guess" and str(x.get("name") or "").strip()
    ]
    return {"form": output["form"], "items": items, "guesses": guesses}


def form_violation(form: str, answer: str) -> str | None:
    """`form` when the answer breaks it, for 한두줄 and 문단 only: a bullet or
    numbered line, or too many non-blank lines. Marker and WATCH lines are
    not content. An answer offering two or more numbered choices is exempt:
    choices the user picks from are read line by line, so the form must not
    push them back into one line."""
    limit = _OUTPUT_FORM_MAX_LINES.get(form)
    if limit is None:
        return None
    body, _ = strip_control_tags(answer or "")
    lines = [line for line in body.split("\n") if line.strip()]
    choices = sum(1 for line in lines if _OUTPUT_CHOICE_LINE_RE.match(line))
    if choices >= _OUTPUT_CHOICE_MIN:
        return None
    if any(_OUTPUT_LIST_LINE_RE.match(line) for line in lines):
        return form
    return form if len(lines) > limit else None


class OutputCheckJudge:
    """Judges the answer against the plan's output with a separate nested
    tool-less claude call. Returns the verdict dict, or None on any failure
    (reason in `status`); a failed judge never blocks."""

    def __init__(
        self,
        *,
        model: str = OUTPUT_CHECK_DEFAULT_MODEL,
        timeout: float = PLAN_CHECK_TIMEOUT,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        executable: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.model = model
        self.timeout = timeout
        self._runner = runner or _run_killable
        self._executable = executable
        self._env = dict(os.environ if env is None else env)
        self.status = "not_run"
        self.elapsed: float | None = None

    def __call__(self, spec: Mapping[str, Any], answer: str) -> dict[str, list[str]] | None:
        if self._env.get(VERIFY_NESTED_ENV):
            self.status = "skip_nested"
            return None
        exe = self._executable or shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
        items = "\n".join(f"- {item}" for item in spec.get("items") or []) or "- (없음)"
        guesses = "\n".join(f"- {g['name']}: {g['value']}" for g in spec.get("guesses") or []) or "- (없음)"
        prompt = (
            f"{_OUTPUT_CHECK_PROMPT}[기대 결과]\n형태: {spec.get('form')}\n항목:\n{items}\n\n"
            f"[추정한 값]\n{guesses}\n\n[답]\n{answer or ''}"
        )
        started = time.monotonic()
        try:
            proc = self._runner(
                [exe, "-p", "--model", self.model, "--tools", "", "--strict-mcp-config",
                 "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "",
                 "--output-format", "json", "--json-schema", json.dumps(_OUTPUT_CHECK_SCHEMA)],
                input=prompt, capture_output=True, text=True, timeout=self.timeout,
                env={**self._env, **ONE_SHOT_JUDGE_ENV, VERIFY_NESTED_ENV: "1"},
            )
        except Exception as exc:  # noqa: BLE001 - a failed judge never blocks
            self.status = "error:" + type(exc).__name__
            self.elapsed = round(time.monotonic() - started, 1)
            return None
        self.elapsed = round(time.monotonic() - started, 1)
        out = proc.stdout or ""
        outer = result_event(out)
        if outer is None:
            self.status = "error:no_json" if "{" not in out else "error:bad_json"
            return None
        try:
            payload: Any = outer.get("structured_output") if "structured_output" in outer else outer
            if any(not isinstance(payload[key], list) for key in _OUTPUT_VERDICT_KEYS):
                raise TypeError("not a list")
            verdict = {key: [str(x).strip() for x in payload[key] if str(x).strip()] for key in _OUTPUT_VERDICT_KEYS}
        except (ValueError, AttributeError, KeyError, TypeError):
            self.status = "error:bad_json"
            return None
        verdict["extra"] = verdict["extra"][:3]
        if not spec.get("guesses"):
            verdict["undisclosed"] = []
        self.status = "ok"
        return verdict


def plan_output_outcome(
    verdict: Mapping[str, Sequence[str]] | None, form_issue: str | None, form: str, *, block_count: int, cap: int,
) -> PlanCheckOutcome:
    """Block reason lines for an output mismatch. `verdict` None
    (judge failed) still blocks on a form issue alone. Past the cap, no block."""
    if block_count >= cap:
        return PlanCheckOutcome(None)
    verdict = verdict or {}
    # missing_items, extra and undisclosed stay in the record only: on real turns
    # they are mostly false positives.
    parts = []
    if verdict.get("unconfirmed_items"):
        parts.append("미확인으로 남긴 항목은 도구로 찾아 채운다: " + ", ".join(verdict["unconfirmed_items"]))
    if form_issue:
        parts.append(f"형태는 {form} 이다")
    if not parts:
        return PlanCheckOutcome(None)
    return PlanCheckOutcome("; ".join(parts) + ". " + OUTPUT_TAIL_NOTE)
