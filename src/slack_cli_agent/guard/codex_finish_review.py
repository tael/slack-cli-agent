"""Finish review for a codex turn: the Claude Stop hook's judgment, run by the bot.

Codex has no Stop hook. After a codex turn ends, the pipeline rebuilds a `Turn`
from the rollout's response items, runs the same `decide()` the Claude hook
runs (guard/finish_hook.py), and when it blocks resumes the same session once
with the reason so the engine reworks the answer.

Pure over its inputs: rollout items, the answer, and a `rework` callable that
resumes the session. The pipeline owns the engine call and the audit write.
Any failure here releases the answer as it was (fail open).
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from slack_cli_agent.guard.finish_checks import STATE_DIR_ENV, ToolCall, Turn
from slack_cli_agent.guard.finish_modes import resolve_rule_modes, rule_observed
from slack_cli_agent.guard.finish_review import (
    ModelClaimVerifier,
    RewriteBudget,
    StopDecision,
    decide,
    draft_key,
    read_knowledge_file,
    resolve_advisor_channel,
    resolve_advisor_model_hint,
    resolve_code_first_channel,
    resolve_owner_turn,
    resolve_rewrite_budget,
    resolve_rule_caps,
    resolve_verify_settings,
    verify_claim_keys,
)

#: A turn is sent back at most once; the reworked draft is judged and recorded only.
MAX_REWORKS = 1

VERDICT_PASS = "pass"
VERDICT_REWORKED_PASS = "reworked_pass"
VERDICT_REWORKED_BLOCKED = "reworked_still_blocked"
VERDICT_RELEASED = "released"
VERDICT_REWORK_FAILED = "rework_failed"
VERDICT_NO_TRANSCRIPT = "no_transcript"
VERDICT_ERROR = "error"

REWORK_PROMPT = (
    "[마무리 점검] 방금 낸 답이 점검에 걸렸다. 사유: {reason}\n"
    "사유를 해소하도록 필요한 도구를 이어서 쓰고, 사용자에게 보낼 최종 답을 처음부터 다시 쓴다. "
    "이 점검 문구는 답에 옮기지 않는다."
)

_JS_TOOL_CALL = re.compile(r"\btools\.([A-Za-z_]\w*)\(")
_JS_CMD = re.compile(r"""\bcmd\s*:\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')""", re.DOTALL)
_ARGS_SNIPPET_CHARS = 400
_BASH_TOOLS = frozenset({"exec_command", "write_stdin", "shell", "local_shell"})
_WEB_TOOLS = frozenset({"web__run", "web_search"})
_EDIT_TOOLS = frozenset({"apply_patch"})


def _output_text(output: Any) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        return " ".join(
            str(part.get("text") or "") for part in output if isinstance(part, Mapping)
        )
    return ""


def _json_object(raw: Any) -> Mapping[str, Any]:
    if isinstance(raw, Mapping):
        return raw
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def _js_command(snippet: str) -> str:
    match = _JS_CMD.search(snippet)
    if match is None:
        return snippet
    literal = match.group(1)
    try:
        return str(json.loads(literal)) if literal.startswith('"') else literal[1:-1]
    except ValueError:
        return literal[1:-1]


def _calls_from_script(script: str) -> list[ToolCall]:
    """One ToolCall per `tools.<name>(` in the exec script, named the way the
    Claude judgments expect: shell is Bash, MCP keeps its mcp__ name."""
    calls: list[ToolCall] = []
    for match in _JS_TOOL_CALL.finditer(script):
        raw_name = match.group(1)
        snippet = script[match.end(): match.end() + _ARGS_SNIPPET_CHARS]
        if raw_name in _BASH_TOOLS:
            calls.append(ToolCall(name="Bash", input={"command": _js_command(snippet)}))
        elif raw_name in _EDIT_TOOLS:
            calls.append(ToolCall(name="Edit", input={"file_path": snippet.strip()}))
        elif raw_name in _WEB_TOOLS:
            calls.append(ToolCall(name="WebSearch", input={"query": snippet.strip()}))
        else:
            calls.append(ToolCall(name=raw_name, input={"arguments": snippet.strip()}))
    if not calls and script.strip():
        calls.append(ToolCall(name="Bash", input={"command": script.strip()[:_ARGS_SNIPPET_CHARS]}))
    return calls


def _namespaced(namespace: Any, name: Any) -> str:
    base = str(name or "")
    prefix = str(namespace or "")
    if not prefix:
        return base
    return prefix + base if prefix.endswith("__") else f"{prefix}__{base}"


def _function_call(item: Mapping[str, Any]) -> ToolCall:
    name = _namespaced(item.get("namespace"), item.get("name"))
    arguments = _json_object(item.get("arguments"))
    if name in _BASH_TOOLS:
        return ToolCall(name="Bash", input={"command": str(arguments.get("cmd") or arguments.get("command") or "")})
    return ToolCall(name=name, input=arguments or {"arguments": str(item.get("arguments") or "")})


def codex_tool_calls(items: Sequence[Mapping[str, Any]]) -> tuple[ToolCall, ...]:
    """Tool calls of a rollout, each paired with its output text.

    A script call (`exec`) can hold several tool invocations; they share the
    script's single output.
    """
    calls: list[ToolCall] = []
    by_call_id: dict[str, list[int]] = {}
    for item in items:
        kind = item.get("type")
        call_id = str(item.get("call_id") or "")
        if kind == "custom_tool_call":
            made = _calls_from_script(str(item.get("input") or ""))
        elif kind == "function_call":
            made = [_function_call(item)]
        elif kind == "web_search_call":
            made = [ToolCall(name="WebSearch", input=_json_object(item.get("action")))]
        elif kind in ("custom_tool_call_output", "function_call_output"):
            text = _output_text(item.get("output"))
            for index in by_call_id.get(call_id, ()):
                calls[index] = replace(calls[index], result=text)
            continue
        else:
            continue
        by_call_id[call_id] = list(range(len(calls), len(calls) + len(made)))
        calls.extend(made)
    return tuple(calls)


def turn_from_codex_items(
    items: Sequence[Mapping[str, Any]],
    *,
    answer: str,
    user_prompt: str,
    env: Mapping[str, str],
    knowledge: str = "",
) -> Turn:
    """The `Turn` the judgments read, from one turn's rollout response items."""
    return Turn(
        answer=answer,
        user_prompt=user_prompt,
        tool_calls=codex_tool_calls(items),
        has_transcript=bool(items),
        is_advisor_channel=resolve_advisor_channel(env),
        advisor_model_hint=resolve_advisor_model_hint(env),
        is_code_first_channel=resolve_code_first_channel(env),
        is_owner_turn=resolve_owner_turn(env),
        is_full_authority=(env.get("TURN_TIER") or "").strip() == "owner_trusted",
        knowledge=knowledge or read_knowledge_file(env),
        state_dir=(env.get(STATE_DIR_ENV) or "").strip(),
    )


@dataclass(frozen=True)
class FinishReviewOutcome:
    """What the review decided, and what it cost."""

    verdict: str
    answer: str
    #: Rule names that blocked the first draft.
    findings: tuple[str, ...] = ()
    #: Rule names that still blocked the reworked draft (recorded, not acted on).
    final_findings: tuple[str, ...] = ()
    reworked: bool = False
    #: Seconds in judgments (cheap rules plus the model verify), both drafts.
    judge_sec: float = 0.0
    #: Seconds in the resumed engine call.
    rework_sec: float = 0.0
    verify_status: str = ""
    #: Rule names a "log" mode finding recorded on the draft that shipped.
    observed: tuple[str, ...] = ()
    error: str = ""
    #: Reason text sent with the rework, for the audit row.
    reason: str = field(default="", repr=False)

    @property
    def blocks(self) -> int:
        return 1 if self.findings else 0

    @property
    def total_sec(self) -> float:
        return self.judge_sec + self.rework_sec

    def audit_fields(self) -> dict[str, Any]:
        record: dict[str, Any] = {
            "engine": "codex",
            "verdict": self.verdict,
            "reworked": self.reworked,
            "findings": list(self.findings),
            "judge_sec": round(self.judge_sec, 2),
            "rework_sec": round(self.rework_sec, 2),
        }
        if self.final_findings:
            record["final_findings"] = list(self.final_findings)
        if self.observed:
            record["observed"] = list(self.observed)
        if self.verify_status:
            record["verify_status"] = self.verify_status
        if self.error:
            record["error"] = self.error
        return {"finish_review": record}


def _names(decision: StopDecision) -> tuple[str, ...]:
    return tuple(dict.fromkeys(f.name for f in decision.findings))


def _observed(decision: StopDecision) -> tuple[str, ...]:
    return tuple(dict.fromkeys(f.name for f in decision.logged))


def review_codex_turn(
    *,
    load_items: Callable[[], Sequence[Mapping[str, Any]] | None],
    answer: str,
    user_prompt: str,
    env: Mapping[str, str],
    rework: Callable[[str], str | None],
    knowledge: str = "",
    seconds_left: float | None = None,
    verifier_factory: Callable[[Turn], ModelClaimVerifier | None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> FinishReviewOutcome:
    """Judges a finished codex turn and sends it back once when it blocks.

    `rework(prompt)` resumes the session and returns the new answer, or None
    when the engine call failed or came back empty. Never raises: any error
    releases `answer` unchanged with the cause in `error`.
    """
    judge_sec = rework_sec = 0.0
    verify_status = ""
    findings: tuple[str, ...] = ()
    reason = ""
    modes = resolve_rule_modes(env)

    def make_verifier(turn: Turn) -> ModelClaimVerifier | None:
        # A verdict that cannot block must not hold the answer for a model call.
        if rule_observed("verify", modes) and rule_observed("left_model", modes):
            return None
        if verifier_factory is not None:
            return verifier_factory(turn)
        enabled, model = resolve_verify_settings(env)
        return ModelClaimVerifier(model=model, env=env, ask_left=turn.is_owner_turn) if enabled else None

    try:
        started = clock()
        items = load_items()
        if not items:
            return FinishReviewOutcome(VERDICT_NO_TRANSCRIPT, answer)
        turn = turn_from_codex_items(items, answer=answer, user_prompt=user_prompt, env=env, knowledge=knowledge)
        budget = RewriteBudget(
            limit=max(resolve_rewrite_budget(env), MAX_REWORKS + 1),
            caps=resolve_rule_caps(env), seconds_left=seconds_left,
        )
        verifier = make_verifier(turn)
        decision = decide(turn, budget=budget, claim_verifier=verifier, modes=modes)
        judge_sec += clock() - started
        verify_status = getattr(verifier, "status", "") or ""
        if decision.action != "block":
            verdict = VERDICT_RELEASED if decision.action == "release" else VERDICT_PASS
            return FinishReviewOutcome(
                verdict, answer, findings=(), judge_sec=judge_sec, verify_status=verify_status,
                final_findings=_names(decision) if decision.action == "release" else (),
                observed=_observed(decision),
            )
        findings = _names(decision)
        reason = decision.to_hook_json().get("reason", "")
    except Exception as exc:  # noqa: BLE001 - a failed review never holds the answer
        return FinishReviewOutcome(
            VERDICT_ERROR, answer, judge_sec=judge_sec, error=f"{type(exc).__name__}: {exc}"[:200],
        )

    started = clock()
    try:
        new_answer = rework(REWORK_PROMPT.format(reason=reason))
    except Exception as exc:  # noqa: BLE001 - the first draft stays the answer
        new_answer = None
        error = f"{type(exc).__name__}: {exc}"[:200]
    else:
        error = ""
    rework_sec += clock() - started
    if not new_answer:
        return FinishReviewOutcome(
            VERDICT_REWORK_FAILED, answer, findings=findings, judge_sec=judge_sec, rework_sec=rework_sec,
            verify_status=verify_status, error=error, reason=reason,
        )

    started = clock()
    final: tuple[str, ...] = ()
    observed: tuple[str, ...] = ()
    try:
        items = load_items() or ()
        again = turn_from_codex_items(items, answer=new_answer, user_prompt=user_prompt, env=env, knowledge=knowledge)
        verifier = make_verifier(again)
        second = decide(
            again, budget=budget.after(decision), claim_verifier=verifier,
            prior_flagged=frozenset(verify_claim_keys(decision)), prior_drafts=(draft_key(answer),), modes=modes,
        )
        verify_status = getattr(verifier, "status", "") or verify_status
        final = _names(second) if second.action != "allow" else ()
        observed = _observed(second)
    except Exception as exc:  # noqa: BLE001 - the reworked draft ships either way
        error = f"{type(exc).__name__}: {exc}"[:200]
    judge_sec += clock() - started
    verdict = VERDICT_REWORKED_BLOCKED if final else VERDICT_REWORKED_PASS
    return FinishReviewOutcome(
        verdict, new_answer, findings=findings, final_findings=final, reworked=True,
        judge_sec=judge_sec, rework_sec=rework_sec, verify_status=verify_status, observed=observed, error=error,
        reason=reason,
    )
