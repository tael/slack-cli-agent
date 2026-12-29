"""Turn value objects, transcript conversion and the built-in judgment checks."""

from __future__ import annotations

import functools
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from slack_cli_agent.core.markers import ASK_TAG, search_tail_tag
from slack_cli_agent.guard import pending_ledger as _ledger
from slack_cli_agent.guard import review_rules as rules
from slack_cli_agent.guard import vocab
from slack_cli_agent.guard.hookkit import STOP_HOOK_FEEDBACK_PREFIX, is_human_input, rows_since_request
from slack_cli_agent.guard.watch import WATCH_RE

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
    failed: bool = False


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
    #: The message only called or greeted the bot: there is no target to look up again.
    short_call: bool = False
    #: The message only complained or reacted: no check or open item is owed on this turn.
    feedback: bool = False
    #: The running bot's state directory, empty when unknown.
    state_dir: str = ""


@dataclass(frozen=True)
class Finding:
    name: str
    detail: str
    guidance: str
    mode: str = rules.MODE_BLOCK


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
                calls[idx] = replace(
                    calls[idx], result=str(body or ""), failed=block.get("is_error") is True
                )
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
    this_turn = rows_since_request(rows)
    answer = last_assistant_message if last_assistant_message is not None else _last_assistant_text(this_turn)
    if not user_prompt:
        user_prompt = next((_message_text(entry) for entry in this_turn if is_human_input(entry)), "")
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


def offer(turn: Turn) -> str | None:
    """The offending line, if the answer's last two lines hand the next,
    reversible step to a human instead of taking it. `[[ASK]]` means this
    is a deliberate approval wait, not an offer, so it's exempt."""
    answer = turn.answer
    if not answer or ASK_TAG in answer:
        return None
    lines = [line for line in answer.splitlines() if line.strip() and not _TAG_LINE.match(line)]
    for line in lines[-2:]:
        if rules.OFFER_RE.search(_QUOTED.sub("", line)):
            return line.strip()
    return None


def _asks_to_proceed(line: str, rhetorical: tuple[str, ...] = rules.RHETORICAL_STEMS) -> str | None:
    """The "shall I/we" question (Korean -lkkayo form) in `line`, if it asks the person whether to act."""
    for match in re.finditer(r"([가-힣]+)까요", line):
        if rules.OPEN_QUESTION_RE.search(line[: match.start()]):
            continue
        stem = match.group(1)
        if (ord(stem[-1]) - rules.HANGUL_BASE) % rules.HANGUL_FINALS != rules.FINAL_RIEUL:
            continue
        if stem.endswith(rhetorical):
            continue
        return match.group(0)
    return None


def deferred(turn: Turn, env: Mapping[str, str] | None = None) -> str | None:
    """The offending line, if the answer hands a check or a reversible next
    step back to the person instead of doing it this turn.

    A lookup is never approval work, so `[[ASK]]` alone does not excuse one;
    it does when the same text names approval work. A check that can only be
    made later is excused by the `[[WATCH: ...]]` that registers it. A question
    about acting is judged on owner turns only: other tiers may lack the tool
    to act.
    """
    answer = turn.answer
    if turn.feedback or not answer:
        return None
    lines = [
        _QUOTED.sub("", line) for line in answer.splitlines() if line.strip() and not _TAG_LINE.match(line)
    ]
    asked = _ledger.has_ask(answer)
    approval_wait = asked and bool(rules.APPROVAL_ACT_RE.search("\n".join(lines)))
    if not approval_wait and not rules.WATCH_TAG_RE.search(answer):
        checked = "\n".join(line for line in lines if not _ledger.describes_skip(line))
        for sentence in re.split(r"[.\n]", checked):
            match = rules.UNCHECKED_RE.search(sentence)
            if not match or rules.NONE_LEFT_RE.search(sentence[match.end():]):
                continue
            if not rules.UNCHECKED_OTHER_SUBJECT_RE.search(sentence) and not rules.APPROVAL_ACT_RE.search(sentence):
                return sentence.strip()[:120]
    ending = lines[-2:]
    for line in ending:
        if rules.APPROVAL_ACT_RE.search(line):
            continue
        if rules.READ_ASK_RE.search(line):
            return line.strip()
        if rules.CHECK_NEEDED_RE.search(line) and not vocab.OTHER_OWNER_RE.search(line):
            return line.strip()
        if not asked and rules.ON_REQUEST_RE.search(line):
            return line.strip()
    rhetorical = rules.RHETORICAL_STEMS + _state_lines(env, RHETORICAL_STEMS_FILE)
    if turn.is_owner_turn and not asked and not rules.APPROVAL_WORK_RE.search("\n".join(lines[-3:])):
        for line in ending:
            if _asks_to_proceed(line, rhetorical):
                return line.strip()
    return None


def _owner_turn_re(env: Mapping[str, str]) -> re.Pattern[str] | None:
    """Pattern for the owner's name followed within a few characters by the word "turn",
    with or without an honorific. The name comes from OWNER_NAME (pipeline._engine_env),
    never hardcoded."""
    name = (env.get("OWNER_NAME") or "").strip()
    if len(name) < 2:
        return None
    return re.compile(re.escape(name) + r"[^.\n,]{0,10}?턴")


def named_turn(turn: Turn, env: Mapping[str, str] | None = None) -> str | None:
    """The first "<name> turn" (honorific optional, or the owner's name) outside quotes, if any."""
    answer = turn.answer
    if not answer:
        return None
    owner_re = _owner_turn_re(os.environ if env is None else env)
    for line in answer.splitlines():
        if _TAG_LINE.match(line):
            continue
        bare = _QUOTED.sub("", line)
        for pattern in (rules.NAMED_TURN_RE, owner_re):
            hit = pattern.search(bare) if pattern else None
            if hit:
                return hit.group(0)
    return None


#: Organization values are profile data, so they live in the bot's state
#: directory, one entry per line with `#` comments, and the package ships none.
STATE_DIR_ENV = "SCA_STATE_DIR"
#: Retired names the answer must not use (plain text).
RETIRED_NAMES_FILE = "retired_names.txt"
#: Codes that are names, not item positions, such as "S3" or "Q1" (a regex
#: matching the whole code per line).
NOT_ITEM_CODES_FILE = "not_item_codes.txt"
#: Signs that a Bash command or a file tool looked at code, such as a
#: checkout directory or a read wrapper (a regex per line).
CODE_MARKERS_FILE = "code_markers.txt"
#: Words that make an answer opening on them doc-centered (a regex per line).
DOC_WORDS_FILE = "doc_words.txt"
#: The bot's own "shall I/we" (-lkkayo) set phrases that offer rather than ask (plain stems).
RHETORICAL_STEMS_FILE = "rhetorical_stems.txt"


@functools.lru_cache(maxsize=32)
def _read_state_file(path: str, mtime_ns: int) -> tuple[str, ...]:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError:
        return ()
    return tuple(s for s in (line.split("#", 1)[0].strip() for line in raw.splitlines()) if s)


def _state_lines(env: Mapping[str, str] | None, name: str) -> tuple[str, ...]:
    state = ((os.environ if env is None else env).get(STATE_DIR_ENV) or "").strip()
    if not state:
        return ()
    path = Path(state) / name
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        return ()
    return _read_state_file(str(path), mtime_ns)


@functools.lru_cache(maxsize=32)
def _alternation(lines: tuple[str, ...], flags: int) -> re.Pattern[str] | None:
    parts: list[str] = []
    for line in lines:
        try:
            re.compile(line)
        except re.error:
            continue
        parts.append(f"(?:{line})")
    return re.compile("|".join(parts), flags) if parts else None


def _state_pattern(env: Mapping[str, str] | None, name: str, flags: int = 0) -> re.Pattern[str] | None:
    """One regex matching any line of a state file; None when it is absent
    or empty. A line that is not a valid regex is skipped."""
    return _alternation(_state_lines(env, name), flags)


def _retired_names(env: Mapping[str, str]) -> tuple[str, ...]:
    return _state_lines(env, RETIRED_NAMES_FILE)


def retired_name(turn: Turn, env: Mapping[str, str] | None = None) -> str | None:
    """The first retired name in the answer that the current request didn't name."""
    answer = turn.answer
    if not answer:
        return None
    names = _retired_names(os.environ if env is None else env)
    if not names:
        return None
    asked = _current_request(turn.user_prompt).casefold()
    body = "\n".join(line for line in answer.splitlines() if not _TAG_LINE.match(line)).casefold()
    for name in names:
        key = name.casefold()
        if key in body and key not in asked:
            return name
    return None


def _is_titled_code(text: str, match: re.Match[str]) -> bool:
    """A lone item code followed by its title names the item, so it is identifiable."""
    if not rules.ITEM_CODE_RE.fullmatch(match.group(0)):
        return False
    if re.search(r"[,·]\s*$", text[: match.start()]):
        return False
    tail = text[match.end():]
    if re.match(r"\s*[,·]", tail):
        return False
    hit = re.match(r"(?:\.\s+|\s+)([가-힣]{2,})", tail)
    if hit:
        return not rules.NOT_TITLE_WORD_RE.search(hit.group(1))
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
            or bool(rules.DECISION_REQUEST_RE.search(line))
            or (line.startswith("**") and line.endswith("**") and "?" in line)
        )
        pending_ask = False
        kept.append((line, is_question))
    kept.reverse()
    return kept


def position_ref(turn: Turn, env: Mapping[str, str] | None = None) -> str | None:
    """The phrase that points at a target by row, line, or item code.

    The reader cannot open the file, so "row 55" or "B5" says nothing. Codes
    listed in NOT_ITEM_CODES_FILE are names, not positions.
    """
    not_item_code = _state_pattern(env, NOT_ITEM_CODES_FILE)
    for line, is_question in _position_ref_lines(turn.answer):
        spans = [m.span() for m in _QUOTED.finditer(line)]
        for match in rules.ROW_TARGET_RE.finditer(line):
            if not any(start <= match.start() < end for start, end in spans):
                return match.group(0)[:60]
        if not is_question:
            continue
        bare = _QUOTED.sub("", line)
        for match in rules.POSITION_RE.finditer(bare):
            if not_item_code is not None and not_item_code.fullmatch(match.group(0)):
                continue
            if _is_titled_code(bare, match):
                continue
            return match.group(0)[:60]
        reply = rules.REPLY_BY_POSITION_RE.search(bare)
        if reply:
            return reply.group(0)[:60]
    return None


def refers_prior(turn: Turn) -> str | None:
    """The phrase that points at an earlier answer, if the text after the
    first sentence is too short to stand alone. A blocked draft was never
    posted, so the reader has no earlier answer to look at."""
    lines = [line for line in turn.answer.splitlines() if line.strip() and not _TAG_LINE.match(line)]
    text = "\n".join(lines).strip()
    match = rules.PRIOR_ANSWER_RE.search(_QUOTED.sub("", text))
    if not match:
        return None
    first = re.search(r"[.!?。]\s|\n", text)
    body = text[first.end():] if first else ""
    if len(body.strip()) >= rules.PRIOR_REF_MIN_BODY:
        return None
    return match.group(0)


_WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_DOC_PATH_RE = re.compile(r"/persona/|/knowledge/|/memory/|/prompts/|/wiki/|\.md\b")


def _write_target(call: ToolCall) -> str | None:
    """The path/command a write touched, or None when the call only reads."""
    if call.name in _WRITE_TOOLS:
        return str(call.input.get("file_path") or call.input.get("notebook_path") or "?")
    if call.name == "Bash":
        cmd = str(call.input.get("command") or "")
        cmd = re.sub(r"\d?>\s*/dev/null|2>&1", "", cmd)
        if "apply-request" in cmd or re.search(r"\bgit\s+(?:commit|push)|\bgh\s+pr\b|apply\.sh", cmd):
            return None
        cmd = re.sub(r">{1,2}\s*['\"]?(?:/tmp|/private/tmp|\$TMPDIR)/\S*", "", cmd)
        if rules.BASH_WRITE_RE.search(cmd) or re.search(r"\.write(?:_text)?\(|open\([^)]*['\"][wa]['\"]", cmd):
            return cmd
    return None


def _fix_claim(answer: str) -> re.Match[str] | None:
    """The first phrase that claims this turn's work fixed or prevented something."""
    for claim in rules.FIX_CLAIM_RE.finditer(answer):
        if rules.FIX_NEGATED_RE.search(answer[max(0, claim.start() - 12): claim.end() + 12]):
            continue
        if rules.FIX_BLOCK_VERB_RE.match(claim.group(0)):
            line = answer[answer.rfind("\n", 0, claim.start()) + 1: claim.start()]
            if rules.FIX_OTHER_ACTOR_RE.search(_QUOTED.sub("", line)):
                continue
        return claim
    return None


def fix_unverified(turn: Turn) -> str | None:
    answer = "\n".join(ln for ln in turn.answer.splitlines() if not _TAG_LINE.match(ln))
    claim = _fix_claim(answer)
    if not claim:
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
    if all(c.failed for c in after):
        return f'recheck_failed:"{claim.group(0)}"'
    request = _current_request(turn.user_prompt)
    if rules.FAIL_WORD_RE.search(request):
        targets = {m.group(0) for m in rules.FAIL_TARGET_RE.finditer(request)}
        targets = {t for t in targets if "." in t}
        blob = "\n".join(_input_blob(c.input) for c in after)
        missed = sorted(t for t in targets if t not in blob)
        if missed:
            return f'target_miss:{",".join(missed[:5])}'
        segments = [seg for c in after for seg in rules.SEGMENT_SPLIT_RE.split(_input_blob(c.input))]
        bypassed = sorted(
            t for t in targets
            if not any(t in seg and not rules.BYPASS_OPT_RE.search(seg) for seg in segments)
        )
        if bypassed:
            return f'target_bypass:{",".join(bypassed[:5])}'
    return None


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
    if not turn.is_full_authority and any(rules.DENIED_RE.search(call.result) for call in turn.tool_calls):
        return None
    lines = [line for line in answer.splitlines() if line.strip() and not _TAG_LINE.match(line)]
    text = _QUOTED.sub("", " ".join(line.strip() for line in lines))
    for match in rules.HANDOFF_WALL_RE.finditer(text):
        window = text[max(0, match.start() - rules.HANDOFF_WINDOW) : match.end() + rules.HANDOFF_WINDOW]
        if rules.HANDOFF_ASK_RE.search(window):
            return window.strip()[:140]
    return None


def handed_off(answer: str) -> bool:
    """True when the answer parks its open items: an `[[ASK]]` approval wait
    or a `[[WATCH: ...]]` follow-up check, which the watch queue re-checks
    after the turn ends."""
    if _ledger.has_ask(answer):
        return True
    return search_tail_tag(WATCH_RE, answer or "") is not None


def left_pending(turn: Turn) -> str | None:
    """The phrase, if an owner turn's answer leaves work open or hands a
    reversible decision back without parking it (see `handed_off`)."""
    if turn.feedback or not turn.is_owner_turn or not turn.answer or handed_off(turn.answer):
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
    if turn.feedback or not turn.is_owner_turn or not turn.pending_ledger or _ledger.has_ask(turn.answer):
        return None
    if any(_is_work(call) for call in turn.tool_calls):
        return None
    if _is_new_instruction(_current_request(turn.user_prompt), turn.pending_ledger):
        return None
    return " | ".join(turn.pending_ledger)[:400]


def _content_words(text: str) -> set[str]:
    words = set()
    for raw in rules.WORD_RE.findall(text.casefold()):
        word = rules.PARTICLE_TAIL_RE.sub("", raw)
        if len(word) >= 2:
            words.add(word)
    return words


def _is_new_instruction(request: str, items: tuple[str, ...]) -> bool:
    """True when the owner's live request asks for something other than the
    open items: it carries its own content and shares no word with them.
    Answering that request is the turn's work; the ledger waits. Without this
    an unrelated question is blocked and the model goes back to the stale item
    instead of answering it."""
    if not request or rules.CONTINUE_RE.search(request):
        return False
    asked = _content_words(request)
    if len(asked) < 2:
        return False
    open_words = _content_words(" ".join(items))
    return not any(a == o or a in o or o in a for a in asked for o in open_words)


def gave_up(turn: Turn) -> str | None:
    """The offending phrase, if the answer admits a lookup failed and the
    same tool wasn't called again this turn to try a different way in."""
    if turn.short_call:
        return None
    answer = turn.answer
    if not answer:
        return None
    match = rules.GAVE_UP_RE.search(_QUOTED.sub("", answer))
    if not match:
        return None
    # Bash is too generic for a call count to mean "tried another way", so the
    # phrase always flags and the rule table caps it at one block.
    return match.group(0)


def stopped_unfinished(turn: Turn) -> str | None:
    """The offending phrase, if the answer ends a do-it task by saying the
    action couldn't be done or there's no means to do it. An answer that
    explicitly waits on a human decision (`[[ASK]]`) is left alone."""
    answer = turn.answer
    if not answer or rules.ASK_LINE_RE.search(answer):
        return None
    match = rules.STOPPED_RE.search(_QUOTED.sub("", answer))
    return match.group(0) if match else None


_PAST_CONVERSATION_END = "===== 여기까지가 지난 대화다 ====="
_CURRENT_SLACK_LINE_RE = re.compile(
    r"^\s*\[(?:\d{1,2}:\d{2}(?::\d{2})?)[^\]]*\]\n(?P<body>[\s\S]*)\Z",
    re.MULTILINE,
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
        rules.SHORT_APPROVAL_RE.fullmatch(authorization_text)
        or rules.OWNER_AUTHORIZATION_RE.search(authorization_text)
    ):
        return None
    match = rules.ASK_APPROVAL_AGAIN_RE.search(_QUOTED.sub("", turn.answer))
    return match.group(0) if match else None


def unable_unlooked(turn: Turn) -> str | None:
    """The inability phrase, if the answer claims it can't see, open, or
    tell something and this turn called no tool at all.

    One tool call of any kind passes: whether that lookup was the right one
    is other judgments' concern. A silent reply is exempt."""
    answer = turn.answer
    if turn.short_call or not answer or turn.tool_calls or "[[침묵]]" in answer:
        return None
    for line in answer.splitlines():
        if _TAG_LINE.match(line):
            continue
        match = rules.UNABLE_RE.search(_QUOTED.sub("", line))
        if match:
            return match.group(0)
    return None


def not_opened(turn: Turn) -> str | None:
    """The offending phrase, if the answer says it skipped opening
    something (a thread, a doc, an attachment) that bears on judgment,
    content, or a completion check."""
    answer = turn.answer
    if not answer:
        return None
    for sentence in re.split(r"[.\n]", _QUOTED.sub("", answer)):
        match = rules.NOT_OPENED_RE.search(sentence)
        if match and not rules.NOT_OPENED_TARGET_RE.search(sentence):
            past = rules.NOT_OPENED_PAST_RE.search(sentence)
            match = past if past and rules.NOT_OPENED_SOURCE_RE.search(sentence) else None
        if not match or rules.NOT_OPENED_SYSTEM_RE.search(sentence):
            continue
        return match.group(0)
    return None


def absence_unopened(turn: Turn) -> str | None:
    """The offending sentence, if the person said some artifact just
    became available this turn and the answer concludes it's absent
    without the turn opening a single file or running an artifact-reading
    command to check."""
    answer, ask = turn.answer, turn.user_prompt
    if not answer or not ask or ask.lstrip().startswith(STOP_HOOK_FEEDBACK_PREFIX) or not rules.READY_RE.search(ask):
        return None
    for sentence in re.split(r"[.\n]", _QUOTED.sub("", answer)):
        match = rules.ABSENCE_RE.search(sentence)
        if not match:
            continue
        for call in turn.tool_calls:
            if call.name in rules.ARTIFACT_OPENING_TOOLS or rules.OPEN_ARTIFACT_RE.search(_input_blob(call.input)):
                return None
        return sentence.strip()[:120]
    return None


def _is_advisor_call(call: ToolCall, hint: str) -> bool:
    if call.name in ("Agent", "Task"):
        # The default advisor worker carries its model in the --agents
        # definition, so the call itself names only the worker.
        if call.input.get("subagent_type") == "advisor":
            return True
        return hint in str(call.input.get("model") or "")
    if call.name == "Bash":
        m = rules.CLI_ADVISOR_RE.search(str(call.input.get("command") or ""))
        return bool(m and hint in m.group(0))
    return False


def advisor_skipped(turn: Turn, *, advisor_model_hint: str = "fable") -> bool:
    """True when this channel requires an advisor call before a decision
    ships, the answer reads as asking for / stating a decision, and no call
    this turn used the advisor model — an `Agent`/`Task` call, or a Bash call
    running the claude CLI with `--model` set to the advisor model."""
    if not turn.answer or not turn.is_advisor_channel:
        return False
    if not rules.ASK_LINE_RE.search(turn.answer) and not rules.DECISION_MARK_RE.search(turn.answer):
        return False
    return not any(_is_advisor_call(call, advisor_model_hint) for call in turn.tool_calls)


def _doc_basis(turn: Turn) -> bool:
    if any(rules.DOC_TOOL_RE.search(call.name) for call in turn.tool_calls):
        return True
    return bool(rules.DOC_LINK_RE.search(turn.answer))


def _code_looked_up(turn: Turn, env: Mapping[str, str] | None = None) -> bool:
    markers = _state_pattern(env, CODE_MARKERS_FILE)
    for call in turn.tool_calls:
        if call.name == "Bash":
            command = str(call.input.get("command") or "")
            if rules.CODE_BASH_RE.search(command) or (markers is not None and markers.search(command)):
                return True
        if call.name in ("Read", "Grep", "Glob") and markers is not None and markers.search(_input_blob(call.input)):
            return True
    return False


def code_first_doc_only(turn: Turn, env: Mapping[str, str] | None = None) -> str | None:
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
    host_link = rules.CODE_HOST_LINK_RE.search(answer)
    doc_link = rules.DOC_LINK_RE.search(answer)
    # Code leads only if the code-host link comes before the doc link (or there
    # is no doc link), and the first paragraph doesn't open on a doc word.
    code_lead = host_link is not None and (doc_link is None or host_link.start() < doc_link.start())
    doc_words = _state_pattern(env, DOC_WORDS_FILE, re.IGNORECASE)
    if doc_words is not None and doc_words.search(answer.strip().split("\n\n", 1)[0]):
        code_lead = False
    looked_up = _code_looked_up(turn, env)
    if looked_up and host_link and code_lead:
        return None
    missing: list[str] = []
    if not looked_up:
        missing.append("코드 조회 없음")
    if not host_link:
        missing.append("소스 저장소 링크 없음")
    elif not code_lead:
        missing.append("문서 중심 서술")
    return " / ".join(missing)


def _call_targets(call: ToolCall) -> set[str]:
    """Identifiers of 6+ chars in the call's input: specific enough that
    seeing one again means the same target was retried, not just the same
    tool used elsewhere."""
    return {token for token in vocab.IDENT_RE.findall(_input_blob(call.input)) if len(token) >= 6}


def denied_unretried(turn: Turn) -> str | None:
    """One target identifier, if the answer carries an unconfirmed-style
    statement and a tool call naming that target was denied this turn
    with no later call retrying the same target a different way."""
    if not turn.answer or not rules.UNCONFIRMED_RE.search(_QUOTED.sub("", turn.answer)):
        return None
    calls = turn.tool_calls
    for i, call in enumerate(calls):
        if not rules.DENIED_RE.search(call.result):
            continue
        targets = _call_targets(call)
        if not targets:
            continue
        # A second call denied in the same way is not recovery, so require a
        # later non-denied result for the same target.
        recovered = any(
            (_call_targets(other) & targets)
            and bool(other.result.strip())
            and not rules.DENIED_RE.search(other.result)
            for other in calls[i + 1 :]
        )
        if not recovered:
            return next(iter(sorted(targets)))
    return None


def _search_kinds(turn: Turn) -> set[str]:
    sources = {**rules.SEARCH_SOURCES, "memory": rules.memory_source_re(turn.state_dir)}
    kinds: set[str] = set()
    for call in turn.tool_calls:
        blob = f"{call.name} {_input_blob(call.input)}"
        kinds.update(kind for kind, pattern in sources.items() if pattern.search(blob))
    return kinds


def ask_before_search(turn: Turn) -> str | None:
    """The searched source kinds, if the answer or this turn's tool calls ask
    for a credential (or call secure-input) after looking in fewer than two
    different kinds of source."""
    answer = _QUOTED.sub("", turn.answer or "")
    if not answer or "[[침묵]]" in answer or not turn.has_transcript:
        return None
    asked = rules.CREDENTIAL_ASK_RE.search(answer) or any(
        "secure-input" in f"{call.name} {_input_blob(call.input)}" for call in turn.tool_calls
    )
    if not asked:
        return None
    kinds = _search_kinds(turn)
    if len(kinds) >= rules.SEARCH_SOURCES_MIN:
        return None
    return f"탐색 원천 {len(kinds)}종({', '.join(sorted(kinds)) or '없음'}), 필요 {rules.SEARCH_SOURCES_MIN}종"


def barrier_stop(turn: Turn) -> str | None:
    """The stop phrase, if the answer stops on a barrier and names no
    bypass route or PR design."""
    answer = _QUOTED.sub("", turn.answer or "")
    if not answer or "[[침묵]]" in answer:
        return None
    match = rules.BARRIER_STOP_RE.search(answer)
    if not match or rules.BYPASS_MARK_RE.search(answer):
        return None
    return match.group(0)


def _claims_done(answer: str) -> bool:
    in_plan = False
    in_table = in_schedule = False
    for line in answer.splitlines():
        if rules.PLAN_HEADING_RE.match(line):
            in_plan = True
            continue
        in_plan = in_plan and bool(rules.LIST_ITEM_RE.match(line))
        is_row = line.lstrip().startswith("|")
        if is_row and not in_table:
            in_schedule = bool(rules.SCHEDULE_HEADER_RE.search(line))
        in_table = is_row
        if is_row and in_schedule:
            label, _, line = line.strip().strip("|").partition("|")
            if rules.DONE_STATED_RE.search(label):
                return True
        if _TAG_LINE.match(line) or rules.EVIDENCE_LINE_RE.match(line) or line.rstrip().endswith("?"):
            continue
        claim = rules.DONE_STATED_RE if in_plan else rules.DONE_CLAIM_RE
        if claim.search(line):
            return True
    return False


def done_without_evidence(turn: Turn) -> str | None:
    """What the evidence lines lack, if the answer claims the work is done
    without a filled evidence line holding an accepted kind and a cross-check
    line."""
    answer = _QUOTED.sub("", turn.answer or "")
    if not answer or "[[침묵]]" in answer:
        return None
    if not _claims_done(answer):
        return None
    missing: list[str] = []
    evidence = [m.group("body") for m in rules.EVIDENCE_LINE_RE.finditer(answer)]
    if not evidence:
        missing.append("증빙 줄 없음")
    elif not any(p.search(body) for body in evidence for p in rules.ACCEPTED_EVIDENCE.values()):
        missing.append("증빙 줄에 인정 증빙 없음")
    if not rules.CROSS_CHECK_LINE_RE.search(answer):
        missing.append("교차 확인 줄 없음")
    return " / ".join(missing) if missing else None
