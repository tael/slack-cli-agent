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

import contextlib
import functools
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

from slack_cli_agent.core.markers import strip_control_tags
from slack_cli_agent.guard import pending_ledger as _ledger
from slack_cli_agent.guard import review_rules as rules
from slack_cli_agent.guard import vocab
from slack_cli_agent.guard.finish_checks import (
    _CURRENT_SLACK_LINE_RE,
    _DOC_PATH_RE,
    _PAST_CONVERSATION_END,
    _QUOTED,
    _READ_TOOLS,
    _TAG_LINE,
    _WRITE_TOOLS,
    CODE_MARKERS_FILE,
    DOC_WORDS_FILE,
    NOT_ITEM_CODES_FILE,
    RETIRED_NAMES_FILE,
    RHETORICAL_STEMS_FILE,
    STATE_DIR_ENV,
    Finding,
    ToolCall,
    Turn,
    _alternation,
    _asks_to_proceed,
    _call_targets,
    _code_looked_up,
    _content_words,
    _current_request,
    _doc_basis,
    _input_blob,
    _is_advisor_call,
    _is_new_instruction,
    _is_titled_code,
    _is_work,
    _last_assistant_text,
    _message_text,
    _owner_turn_re,
    _position_ref_lines,
    _read_state_file,
    _retired_names,
    _state_lines,
    _state_pattern,
    _tool_calls_in,
    _write_target,
    absence_unopened,
    advisor_skipped,
    code_first_doc_only,
    deferred,
    denied_unretried,
    fix_unverified,
    gave_up,
    handoff,
    ledger_unworked,
    left_pending,
    named_turn,
    not_opened,
    offer,
    position_ref,
    redundant_approval,
    refers_prior,
    retired_name,
    stopped_unfinished,
    turn_from_transcript_rows,
    unable_unlooked,
)
from slack_cli_agent.guard.plan_start import ONE_SHOT_JUDGE_ENV, result_event
from slack_cli_agent.guard.pretool.plan_gate import OUTPUT_DROP, OUTPUT_KEEP, intake_view

__all__ = [
    "CODE_MARKERS_FILE",
    "DOC_WORDS_FILE",
    "NOT_ITEM_CODES_FILE",
    "RETIRED_NAMES_FILE",
    "RHETORICAL_STEMS_FILE",
    "STATE_DIR_ENV",
    "_CURRENT_SLACK_LINE_RE",
    "_DOC_PATH_RE",
    "_PAST_CONVERSATION_END",
    "_QUOTED",
    "_READ_TOOLS",
    "_TAG_LINE",
    "_WRITE_TOOLS",
    "Finding",
    "ToolCall",
    "Turn",
    "_alternation",
    "_asks_to_proceed",
    "_call_targets",
    "_code_looked_up",
    "_content_words",
    "_current_request",
    "_doc_basis",
    "_input_blob",
    "_is_advisor_call",
    "_is_new_instruction",
    "_is_titled_code",
    "_is_work",
    "_last_assistant_text",
    "_message_text",
    "_owner_turn_re",
    "_position_ref_lines",
    "_read_state_file",
    "_retired_names",
    "_state_lines",
    "_state_pattern",
    "_tool_calls_in",
    "_write_target",
    "absence_unopened",
    "advisor_skipped",
    "code_first_doc_only",
    "deferred",
    "denied_unretried",
    "fix_unverified",
    "gave_up",
    "handoff",
    "ledger_unworked",
    "left_pending",
    "named_turn",
    "not_opened",
    "offer",
    "position_ref",
    "redundant_approval",
    "refers_prior",
    "retired_name",
    "stopped_unfinished",
    "turn_from_transcript_rows",
    "unable_unlooked",
]

HOOK_SCRIPT = Path(__file__).resolve()


#: Verify blocks after which the check blocks only on sentences new in the
#: rewrite (`prior_drafts`) that no earlier block flagged (`prior_flagged`), so
#: a rewrite can't keep bouncing on the same claim.
VERIFY_MAX_BLOCKS = 1
#: Env var capping the verify rule's own blocks per turn. Unset leaves verify
#: to the turn's rewrite budget alone.
VERIFY_MAX_BLOCKS_ENV = "SCA_FINISH_VERIFY_MAX_BLOCKS"
#: How many times one turn may be sent back for a rewrite, whichever check
#: blocks: the rule table, model verify, plan check and output check share it.
REWRITE_BUDGET = 2
REWRITE_BUDGET_ENV = "SCA_FINISH_REWRITE_BUDGET"
#: Comma-separated "rule=mode" pairs that override the table's mode.
RULE_MODES_ENV = "SCA_FINISH_RULE_MODES"
#: Seconds any nested model judge may take.
JUDGE_TIMEOUT = 90
#: Turn seconds kept for the rewrite itself. Closer to the deadline a finding
#: releases the stop instead of blocking it.
RELEASE_SEC = 240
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
    if rules.SELF_RATE_RE.search(prose):
        return True
    return len(stripped) >= rules.VERIFY_MIN_LEN and bool(rules.CLAIM_MARK_RE.search(body))


#: `answer, evidence text -> unsupported sentences`. The engine's Stop hook
#: uses `ModelClaimVerifier` (a nested `claude -p` call);
#: `heuristic_claim_verifier` is the subprocess-free default of the pure
#: `unsupported_claims()` function so unit tests never spawn a model.
ClaimVerifier = Callable[[str, str], Sequence[str]]


def heuristic_claim_verifier(answer: str, evidence: str) -> list[str]:
    """Flags sentences carrying a 2+ digit number that doesn't appear
    anywhere in this turn's tool-result text."""
    numbers_seen = set(vocab.NUMBER_RE.findall(evidence))
    findings: list[str] = []
    for raw_sentence in re.split(r"[.\n]", _QUOTED.sub("", answer or "")):
        sentence = raw_sentence.strip()
        if not sentence or not rules.CLAIM_MARK_RE.search(sentence):
            continue
        numbers = [n for n in vocab.NUMBER_RE.findall(sentence) if len(n.replace(",", "")) >= 2]
        if numbers and not any(n in numbers_seen for n in numbers):
            findings.append(sentence[:160])
    return findings[:3]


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
    keys = {k for k in vocab.IDENT_RE.findall(answer or "") if len(k) >= 4}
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
    "[근거] 맨 앞 '[이 요청의 값' 으로 시작하는 블록의 스레드 좌표, 첨부 파일명, 받아쓴 말, "
    "'> ' 접두가 붙은 참고 발췌의 내용은 이번 요청의 입력값이므로 근거로 인정한다.\n"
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
        timeout: float = JUDGE_TIMEOUT,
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
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        # already timed out; just stop waiting
        with contextlib.suppress(Exception):
            proc.communicate(timeout=5)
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


def _non_negative_int(raw: str | None) -> int | None:
    try:
        value = int((raw or "").strip())
    except ValueError:
        return None
    return value if value >= 0 else None


def resolve_rewrite_budget(env: Mapping[str, str]) -> int:
    """The turn's rewrite budget from SCA_FINISH_REWRITE_BUDGET, or
    REWRITE_BUDGET when unset or not a non-negative integer."""
    value = _non_negative_int(env.get(REWRITE_BUDGET_ENV))
    return REWRITE_BUDGET if value is None else value


def resolve_rule_caps(env: Mapping[str, str]) -> dict[str, int]:
    """Per-rule block caps the env overrides: SCA_FINISH_VERIFY_MAX_BLOCKS
    for verify, SCA_PLAN_CHECK_MAX_BLOCKS for the plan and output checks."""
    caps: dict[str, int] = {}
    verify = _non_negative_int(env.get(VERIFY_MAX_BLOCKS_ENV))
    if verify is not None:
        caps["verify"] = verify
    plan = _non_negative_int(env.get(PLAN_CHECK_MAX_BLOCKS_ENV))
    if plan is not None:
        caps["plan_check"] = caps["plan_output"] = plan
    return caps


def resolve_rule_modes(env: Mapping[str, str]) -> dict[str, str]:
    """Rule modes SCA_FINISH_RULE_MODES overrides; malformed pairs are ignored."""
    modes: dict[str, str] = {}
    for pair in (env.get(RULE_MODES_ENV) or "").split(","):
        name, sep, mode = pair.partition("=")
        if sep and name.strip() and mode.strip() in rules.MODES:
            modes[name.strip()] = mode.strip()
    return modes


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


def advisor_skipped_check(turn: Turn) -> str | None:
    hint = turn.advisor_model_hint
    skipped = advisor_skipped(turn, advisor_model_hint=hint) if hint else advisor_skipped(turn)
    return "결정 요청인데 조언자 호출이 없다" if skipped else None


def unsupported_claims_check(turn: Turn) -> str | None:
    claims = unsupported_claims(turn)
    return " | ".join(claims) if claims else None


#: `Turn -> detail string or None`. `None` means this rule found nothing.
JudgmentCheck = Callable[[Turn], str | None]
#: `detail string -> guidance text shown to the model`.
JudgmentGuidance = Callable[[str], str]


@dataclass(frozen=True)
class JudgmentRule:
    name: str
    check: JudgmentCheck
    guidance: JudgmentGuidance
    mode: str = rules.MODE_BLOCK
    max_blocks: int | None = None


class JudgmentRegistry:
    """Open set of Stop-hook judgments, keyed by name.

    Same registration shape as `engine.environment.EngineEnvironmentPolicyRegistry`:
    a profile plugin adds a domain rule with `registry.register(...)` rather
    than this module growing an organization's regexes.
    """

    def __init__(self) -> None:
        self._rules: dict[str, JudgmentRule] = {}

    def register(
        self, name: str, check: JudgmentCheck, guidance: JudgmentGuidance, *,
        mode: str = rules.MODE_BLOCK, max_blocks: int | None = None,
    ) -> None:
        """Registers (or overwrites) a judgment under `name`. A "log" rule's
        findings are recorded and never block."""
        if mode not in rules.MODES:
            raise ValueError(f"알 수 없는 규칙 모드: {mode}")
        self._rules[name] = JudgmentRule(name=name, check=check, guidance=guidance, mode=mode, max_blocks=max_blocks)

    def unregister(self, name: str) -> None:
        """No-op if `name` isn't registered. Tests that mutate a shared
        registry must call this in a `finally` block so one test's
        registration can't leak into the next."""
        self._rules.pop(name, None)

    def names(self) -> list[str]:
        return sorted(self._rules)

    def rules(self) -> dict[str, JudgmentRule]:
        """The registered rules in evaluation order."""
        return dict(self._rules)

    def evaluate(self, turn: Turn, *, skip: Sequence[str] = ()) -> list[Finding]:
        findings = []
        for rule in self._rules.values():
            if rule.name in skip:
                continue
            hit = rule.check(turn)
            if hit:
                findings.append(Finding(name=rule.name, detail=hit, guidance=rule.guidance(hit), mode=rule.mode))
        return findings


def _cc_is_primary(name: str) -> bool:
    return not name.startswith(rules.CC_SECONDARY_TOOLS)


def _cc_tool_numbers(turn: Turn) -> set[float]:
    out: set[float] = set()
    for call in turn.tool_calls:
        for n in vocab.NUMBER_RE.findall(call.result or ""):
            with contextlib.suppress(ValueError):
                out.add(float(n.replace(",", "")))
    return out


def _cc_grounded(text: str, nums: set[float]) -> bool:
    """True if any number in text matches a tool-result number, allowing
    unit scaling and rounding. Single-digit integers don't count."""
    for n in vocab.NUMBER_RE.findall(rules.CC_DATE_LIKE_RE.sub(" ", text)):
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
        if any(abs(t / s - x) <= tol for t in nums for s in rules.CC_SCALES):
            return True
    return False


def _cc_why_blocks(answer: str) -> list[str]:
    blocks: list[list[str]] = []
    cur: list[str] | None = None
    for line in answer.splitlines():
        if rules.CC_WHY_LINE_RE.match(line):
            if cur:
                blocks.append(cur)
            cur = [line]
        elif cur is not None and line.startswith(("#", "- ")):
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
    """Problems of a "why" chain answer, joined; None if not a chain or clean."""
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
        h = rules.CC_HEDGE_RE.search(b)
        if h:
            probs.append(f'단계 "{head}" 에 추정 표현 "{h.group(0)}"')
        if not _cc_grounded(b, nums) and not any(
            len(t) >= 8 and t in corpus for t in vocab.IDENT_RE.findall(b)
        ):
            probs.append(f'단계 "{head}" 에 이번 턴 도구 결과로 뒷받침되는 수치나 식별자가 없음')
    rb = _cc_refute_block(body)
    if rb is None:
        probs.append("반증 확인 줄이 없음")
    else:
        if not _cc_grounded(rb, nums):
            probs.append("반증 줄에 도구 결과 수치가 없음")
        # "The hypothesis broke" is a normal statement on a rebuttal line, so the hypothesis word is stripped.
        h = rules.CC_HEDGE_RE.search(rb.replace("가설", ""))
        if h:
            probs.append(f'반증 줄에 추정 표현 "{h.group(0)}"')
    u = rules.CC_UNVERIFIED_HEAD_RE.search(body)
    if u:
        probs.append(f'미확인 섹션 제목 "{u.group(0).strip()}"')
    for line in body.splitlines():
        if vocab.CHECK_NEEDED_RE.search(line) and not vocab.OTHER_OWNER_RE.search(line):
            probs.append(f'직접 할 수 있는 검증을 넘김 "{line.strip()[:60]}"')
    return "; ".join(probs) if probs else None


#: The table rows by name, for guidance outside the registry (model verify, left_model).
RULE_SPECS: dict[str, rules.RuleSpec] = {spec.name: spec for spec in rules.RULES}


def render_guidance(spec: rules.RuleSpec, hit: str) -> str:
    """`spec.guidance` filled in for one finding's detail."""
    why = hit
    if spec.reasons:
        kind, _, target = hit.partition(":")
        if kind in spec.reasons:
            why = spec.reasons[kind].format(target=target)
    return spec.guidance.format(hit=hit, why=why)


def guidance_for(name: str, hit: str) -> str:
    return render_guidance(RULE_SPECS[name], hit)


def load_rules(specs: Sequence[rules.RuleSpec] = rules.RULES) -> JudgmentRegistry:
    """A registry of the table rows that name a check in this module, in table order."""
    registry = JudgmentRegistry()
    for spec in specs:
        if spec.check is None:
            continue
        registry.register(
            spec.name, globals()[spec.check], functools.partial(render_guidance, spec),
            mode=spec.mode, max_blocks=spec.max_blocks,
        )
    return registry


#: This module's default registry — the common judgments, built in. A profile
#: plugin extends it via `default_registry.register(name, check, guidance)`
#: instead of editing this module.
default_registry = load_rules()


@dataclass(frozen=True)
class StopDecision:
    action: str  # "block" | "allow" | "release"
    findings: tuple[Finding, ...] = ()
    #: Findings of "log" mode rules: recorded, never shown to the model.
    logged: tuple[Finding, ...] = ()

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


@dataclass(frozen=True)
class RewriteBudget:
    """How often one turn may still be sent back, as one count.

    `spent` is the blocks this turn already took, whichever check made them,
    and `by_rule` the same blocks per rule, for the per-rule caps (the rule
    table's `max_blocks`, overridden by `caps`). `seconds_left` is the turn
    deadline (`time_left`): a model judge runs only when a judge and a rewrite
    still fit, and a finding past `release_sec` releases the stop.
    """

    limit: int = REWRITE_BUDGET
    spent: int = 0
    by_rule: Mapping[str, int] = field(default_factory=dict)
    caps: Mapping[str, int] = field(default_factory=dict)
    seconds_left: float | None = None
    release_sec: float = RELEASE_SEC
    judge_timeout: float = JUDGE_TIMEOUT

    @property
    def exhausted(self) -> bool:
        return self.spent >= self.limit

    @property
    def too_late(self) -> bool:
        return self.seconds_left is not None and self.seconds_left < self.release_sec

    def judge_fits(self) -> bool:
        if self.exhausted:
            return False
        return self.seconds_left is None or self.seconds_left > self.release_sec + self.judge_timeout

    def rule_open(self, name: str, default_cap: int | None = None) -> bool:
        cap = self.caps.get(name, default_cap if name not in RULE_SPECS else RULE_SPECS[name].max_blocks)
        return cap is None or self.by_rule.get(name, 0) < cap

    def after(self, decision: StopDecision) -> RewriteBudget:
        """This budget once `decision` is applied: a block spends one rewrite
        and one block of every rule it named."""
        if decision.action != "block":
            return self
        by_rule = dict(self.by_rule)
        for finding in decision.findings:
            by_rule[finding.name] = by_rule.get(finding.name, 0) + 1
        return replace(self, spent=self.spent + 1, by_rule=by_rule)


def review(
    turn: Turn,
    *,
    registry: JudgmentRegistry | None = None,
    budget: RewriteBudget | None = None,
    claim_verifier: ClaimVerifier | None = None,
    prior_flagged: frozenset[str] = frozenset(),
    prior_drafts: Sequence[str] = (),
) -> list[Finding]:
    """Every finding for one turn draft, so the first block can name them all.

    The model verify runs beside the cheap rules, not only when they found
    nothing. It is skipped once its cap or the budget is spent, or when a
    judge and a rewrite no longer fit before the deadline. Past
    VERIFY_MAX_BLOCKS verify blocks it flags only sentences that no earlier
    block flagged (`prior_flagged`) and that were not in a blocked draft
    (`prior_drafts`, see `carried_over`).
    """
    budget = budget or RewriteBudget()
    active_registry = default_registry if registry is None else registry
    caps = {name: rule.max_blocks for name, rule in active_registry.rules().items()}
    skip = ("verify",) if claim_verifier is not None else ()
    findings = [
        f for f in active_registry.evaluate(turn, skip=skip) if budget.rule_open(f.name, caps.get(f.name))
    ]
    if claim_verifier is None or not budget.judge_fits():
        return findings
    if budget.rule_open("verify"):
        claims = unsupported_claims(turn, verifier=claim_verifier)
        if budget.by_rule.get("verify", 0) >= VERIFY_MAX_BLOCKS:
            claims = [c for c in claims if claim_key(c) not in prior_flagged and not carried_over(c, prior_drafts)]
        if claims:
            hit = " | ".join(claims)
            findings.append(Finding(name="verify", detail=hit, guidance=guidance_for("verify", hit),
                                    mode=RULE_SPECS["verify"].mode))
    left = list(getattr(claim_verifier, "left", None) or [])
    if left and budget.rule_open("left_model") and turn.is_owner_turn and not _ledger.has_ask(turn.answer):
        hit = " | ".join(left)
        findings.append(Finding(name="left_model", detail=hit, guidance=guidance_for("left_model", hit),
                                mode=RULE_SPECS["left_model"].mode))
    return findings


def settle(
    findings: Sequence[Finding], *, budget: RewriteBudget | None = None, modes: Mapping[str, str] | None = None,
) -> StopDecision:
    """The Stop decision for this draft's findings: "log" mode findings are
    only recorded, the rest block unless the budget is spent or the deadline
    is too close."""
    budget = budget or RewriteBudget()
    modes = modes or {}
    blocking: list[Finding] = []
    logged: list[Finding] = []
    for finding in findings:
        mode = modes.get(finding.name, finding.mode)
        (logged if mode == rules.MODE_LOG else blocking).append(replace(finding, mode=mode))
    if not blocking:
        return StopDecision(action="allow", logged=tuple(logged))
    if budget.too_late or budget.exhausted:
        return StopDecision(action="release", findings=tuple(blocking), logged=tuple(logged))
    return StopDecision(action="block", findings=tuple(blocking), logged=tuple(logged))


def decide(
    turn: Turn,
    *,
    registry: JudgmentRegistry | None = None,
    budget: RewriteBudget | None = None,
    claim_verifier: ClaimVerifier | None = None,
    prior_flagged: frozenset[str] = frozenset(),
    prior_drafts: Sequence[str] = (),
    extra: Sequence[Finding] = (),
    modes: Mapping[str, str] | None = None,
) -> StopDecision:
    """The Stop-hook decision for one turn: `review` then `settle`.

    `budget` carries what this turn already spent and how much time is left
    as plain values rather than this function reading a counter file or
    `os.environ`, so it stays a pure function a test can call directly.
    Persisting it across hook invocations (each Stop event is a fresh
    process) is guard/finish_hook.py's job. `extra` are findings the hook's
    own judges made (plan and output checks); they join the same block.

    A transcript-less turn (`has_transcript=False`) always allows: there's
    no evidence to judge, and judging anyway would block every such turn,
    including ones that did the work.
    """
    if not turn.has_transcript:
        return StopDecision(action="allow")
    findings = review(
        turn, registry=registry, budget=budget, claim_verifier=claim_verifier,
        prior_flagged=prior_flagged, prior_drafts=prior_drafts,
    )
    return settle([*findings, *extra], budget=budget, modes=modes)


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
#: Caps the plan and output checks' own blocks (resolve_rule_caps). The rule
#: table's cap applies when unset.
PLAN_CHECK_MAX_BLOCKS_ENV = "SCA_PLAN_CHECK_MAX_BLOCKS"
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
        timeout: float = JUDGE_TIMEOUT,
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
    marked as unconfirmed. Past the cap, or for a check text already blocked on, no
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
#: Forms whose violation block_form blocks. A paragraph-form answer in the owner's bullet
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
    "- extra: [기대 결과] 에 없는데 [답] 에 덧붙은 내용 한 줄 요약(최대 3개). 항목을 밝히는 데 쓴 근거 표시, "
    f"추정값 공개 문장, {OUTPUT_KEEP}는 덧붙임이 아니다. {OUTPUT_DROP}은 덧붙임이다\n"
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
    """`form` when the answer breaks it, for the one-or-two-line and paragraph forms only: a bullet or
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
        timeout: float = JUDGE_TIMEOUT,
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
