"""Stop hook entry script: wires guard/finish_review.py's judgments into
Claude Code's Stop event.

This is the wiring finish_review.py's module docstring asks for: read
the hook JSON from stdin, build a `Turn` from the transcript, load (and
persist) the turn's rewrite budget, run `review()` and the plan judges,
`settle()` their findings, and print the result.

Per-turn rewrite budget: one state file per turn holds every block the turn
took (finish_review.RewriteBudget) plus the sentences and drafts the repeat
filters need. It is keyed by session_id plus the first row's `uuid` (falling
back to its `timestamp`) of the rows since the last real human message, a
key that changes once a new turn starts, so a released or allowed turn
leaves nothing behind for the next turn in the same session. The state
directory is FINISH_HOOK_STATE_DIR when set, otherwise the transcript file's
own directory. If neither is writable the budget reads as unspent every
time: the Stop hook still works, it only loses the backstop within a turn.

Quality rules only record by default (finish_modes.resolve_rule_modes). A
model judge whose rule only records runs in a detached process on the draft
that ships, so it never delays the post; one whose rule blocks runs inline,
beside the cheap rules, so the first block names every finding.

Unlike the PreToolUse guards in guard/pretool/, this module imports
guard.finish_review -- allowed because, per finish_review.py's docstring,
the Stop hook runs through the bot's own sys.executable, which (unlike the
restricted *environment* claude's subprocess gets) still resolves its own
installed site-packages, slack_cli_agent included.

Never blocks a turn through failure: any exception here is swallowed and
nothing is printed, same as an "allow" decision would do.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

from slack_cli_agent.core.markers import missing_recipient_prompt, strip_control_tags
from slack_cli_agent.guard import asked_check, hookkit, lite, lite_change, pending_ledger, plan_prestart
from slack_cli_agent.guard.delegation import AGENT_TOOLS, delegation_from_env
from slack_cli_agent.guard.figurative import Precompute
from slack_cli_agent.guard.finish_checks import gave_up, handed_off, plan_retried
from slack_cli_agent.guard.finish_env_diff import loosened
from slack_cli_agent.guard.finish_evidence import turn_evidence
from slack_cli_agent.guard.finish_modes import resolve_rule_modes, rule_observed
from slack_cli_agent.guard.finish_review import (
    FORM_BLOCK_FORMS,
    RULE_SPECS,
    Finding,
    ModelClaimVerifier,
    OutputCheckJudge,
    PlanCheckJudge,
    PlanCheckOutcome,
    RewriteBudget,
    StopDecision,
    Turn,
    _turn_evidence,
    draft_key,
    form_violation,
    needs_verification,
    plan_check_enabled,
    plan_check_outcome,
    plan_checks,
    plan_output_mode,
    plan_output_outcome,
    plan_output_spec,
    read_knowledge_file,
    resolve_advisor_channel,
    resolve_advisor_model_hint,
    resolve_code_first_channel,
    resolve_owner_turn,
    resolve_rewrite_budget,
    resolve_rule_caps,
    resolve_verify_settings,
    review,
    settle,
    time_left,
    turn_from_transcript_rows,
    verify_claim_keys,
)
from slack_cli_agent.guard.pretool import agent_cap
from slack_cli_agent.guard.pretool.plan_gate import injected_path as plan_gate_injected_path
from slack_cli_agent.guard.pretool.plan_gate import output_reminder, turn_guidance
from slack_cli_agent.guard.review_rules import MODE_LOG
from slack_cli_agent.guard.short_call import feedback_turn, short_call
from slack_cli_agent.storage.stop_outcome import OUTCOME_ALLOW, OUTCOME_BLOCK, OUTCOME_DEFER, record_outcome

#: For the engine adapter that builds the hook command.
HOOK_SCRIPT = Path(__file__).resolve()

_CAPPED_NOTE = (
    "단, 이번 요청은 {cap} 상한({detail})에 닿아 작업자(Agent) 호출이 거부된다. 위 안내에 재조회나 재위임이 있어도 "
    "작업자를 부르지 않는다. 지금 가진 결과로 근거 없는 문장을 고치거나 미확인으로 표시해 답을 다시 쓴다."
)
#: A delegating turn over a cap has its direct reads denied too.
_CAPPED_NO_DIRECT = " 메인 직접 조회도 거부되므로 도구를 부르지 않는다."


def _capped_note(transcript_path: str) -> str:
    """What a block adds when the request can no longer start workers, else ""."""
    with contextlib.suppress(Exception):
        found = agent_cap.reached(hookkit.Call({"transcript_path": transcript_path}))
        if found is not None:
            note = _CAPPED_NOTE.format(cap=found[0], detail=found[1])
            return note + (_CAPPED_NO_DIRECT if delegation_from_env() else "")
    return ""


def _state_dir(payload: dict[str, Any]) -> Path | None:
    env_dir = os.environ.get("FINISH_HOOK_STATE_DIR")
    if env_dir:
        return Path(env_dir)
    transcript = payload.get("transcript_path")
    if not transcript:
        return None
    try:
        return Path(transcript).resolve().parent
    except OSError:
        return None


def _turn_key(session_id: object, this_turn_rows: Sequence[Mapping[str, object]]) -> str:
    anchor = ""
    if this_turn_rows:
        first = this_turn_rows[0]
        anchor = str(first.get("uuid") or first.get("timestamp") or "")
    anchor = re.sub(r"[^A-Za-z0-9]", "", anchor)[:40]
    sid = re.sub(r"[^A-Za-z0-9_-]", "_", str(session_id or "nosession"))
    return f"{sid}-{anchor}" if anchor else sid


def _budget_path(state_dir: Path, key: str) -> Path:
    return state_dir / f"finish-hook-{key}.budget.json"


def _read_state(path: Path | None) -> dict[str, Any]:
    """The turn's saved budget state; empty when missing or unreadable."""
    if path is None:
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):  # missing or bad file means nothing spent yet
        return {}
    return value if isinstance(value, dict) else {}


def _write_state(path: Path, state: Mapping[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    except OSError:
        pass


def _strings(value: object) -> tuple[str, ...]:
    return tuple(str(v) for v in value) if isinstance(value, list) else ()


def _budget_from(state: Mapping[str, Any], env: Mapping[str, str]) -> RewriteBudget:
    by_rule = state.get("by_rule")
    spent = state.get("spent")
    return RewriteBudget(
        limit=resolve_rewrite_budget(env),
        spent=spent if isinstance(spent, int) else 0,
        by_rule={str(k): v for k, v in by_rule.items() if isinstance(v, int)} if isinstance(by_rule, dict) else {},
        caps=resolve_rule_caps(env),
        seconds_left=time_left(env),
    )


def _next_state(
    state: Mapping[str, Any], budget: RewriteBudget, decision: StopDecision, answer: str, plan_keys: frozenset[str],
) -> dict[str, Any]:
    """The state after a block: the budget spent, and the verify sentences,
    draft and plan-check criteria the next round must not re-block on."""
    after = budget.after(decision)
    names = {f.name for f in decision.findings}
    flagged = set(_strings(state.get("flagged"))) | verify_claim_keys(decision)
    saved_plan_keys = set(_strings(state.get("plan_keys")))
    if "plan_check" in names:
        saved_plan_keys |= plan_keys
    return {
        "spent": after.spent, "by_rule": dict(after.by_rule), "flagged": sorted(flagged),
        "drafts": [*_strings(state.get("drafts")), draft_key(answer)], "plan_keys": sorted(saved_plan_keys),
    }


def _retire_old_block_log(state_dir: Path) -> None:
    """Renames the block log no code writes any more, so a reader counting
    blocks does not pick it over the verify log. The records are kept."""
    old = state_dir / "finish-hook-blocks.jsonl"
    retired = old.with_name(old.name + ".retired")
    if old.is_file() and not retired.exists():
        old.rename(retired)


def _log_verify(state_dir: Path | None, record: dict[str, Any],
                name: str = "finish-hook-verify.jsonl") -> None:
    """Appends one verify record (status, findings, decision) so a skipped
    or failed model check is visible afterwards instead of silent."""
    if state_dir is None:
        return
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        _retire_old_block_log(state_dir)
        with open(state_dir / name, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _make_plan_check_judge(model: str) -> PlanCheckJudge:
    return PlanCheckJudge(model=model)


def _read_plan(transcript_path: str) -> object:
    try:
        return json.loads(Path(transcript_path + ".plan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _record_lite_shadow(transcript_path: str, turn: Turn) -> None:
    """Append the turn's row when the plan was judged lite: run as branch (shadow) or still lite (opened)."""
    plan = _read_plan(transcript_path) if transcript_path else None
    if not isinstance(plan, dict):
        return
    opened = lite.path_open(plan) and plan.get("type") == "lite"
    if not (plan.get("lite_shadow") or opened):
        return
    with contextlib.suppress(Exception):
        started = plan.get("started_at")
        elapsed = max(time.time() - float(started), 0.0) if isinstance(started, (int, float)) else 0.0
        tools = sum(1 for call in turn.tool_calls if call.name not in AGENT_TOOLS)
        key = os.environ.get("TURN_ID") or transcript_path
        if opened:
            lite.opened_record(key, tools, elapsed)
        else:
            lite.shadow_record(key, True, tools, elapsed)


def _plan_or_none(transcript_path: str) -> dict[str, Any] | None:
    plan = _read_plan(transcript_path) if transcript_path else None
    return plan if isinstance(plan, dict) else None


def _run_plan_check(
    *, turn: Turn, transcript_path: str, state_dir: Path | None, budget: RewriteBudget, prior_keys: frozenset[str],
    model: str, session_id: object,
) -> tuple[Finding | None, frozenset[str]]:
    """The answer against the plan's checks: a finding and the criteria it
    names, or (None, empty). A rule that only records is judged after the
    decision instead (`_observed_job`). Never raises into the stop."""
    if rule_observed("plan_check", resolve_rule_modes(os.environ)):
        return None, frozenset()
    if not plan_check_enabled(os.environ) or not transcript_path or not turn.has_transcript:
        return None, frozenset()
    checks = plan_checks(_read_plan(transcript_path))
    if not checks:
        return None, frozenset()
    record: dict[str, Any] = {
        "t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session_id or ""), "model": model,
        "checks": len(checks), "round": budget.by_rule.get("plan_check", 0) + 1,
    }
    if not budget.judge_fits():
        _log_verify(state_dir, {**record, "status": "skip_budget"}, name="finish-hook-plan-check.jsonl")
        return None, frozenset()
    judge = _make_plan_check_judge(model)
    results = judge(checks, turn.answer, _turn_evidence(turn))
    cap = 1 if budget.rule_open("plan_check") else 0
    outcome = (
        plan_check_outcome(results, prior_keys=prior_keys, block_count=0, cap=cap)
        if results is not None else PlanCheckOutcome(None)
    )
    blocked = outcome.reason is not None
    record.update(status=judge.status, blocked=blocked, results=results or [], elapsed_sec=judge.elapsed)
    with contextlib.suppress(OSError):
        Path(transcript_path + ".plan.checks.json").write_text(
            json.dumps({k: record[k] for k in ("results", "blocked", "round", "status")}, ensure_ascii=False),
            encoding="utf-8",
        )
    _log_verify(state_dir, record, name="finish-hook-plan-check.jsonl")
    if outcome.reason is None:
        return None, frozenset()
    return Finding(name="plan_check", detail=outcome.reason, guidance=outcome.reason), outcome.keys


def _make_asked_judge() -> asked_check.AskedJudge:
    return asked_check.AskedJudge()


def _run_asked_check(
    *, turn: Turn, state_dir: Path | None, budget: RewriteBudget, session_id: object,
) -> list[str] | None:
    """The unverified lines that answer an asked item, or None to leave the
    lookup-failure finding as it is. A log mode finding demands no re-query, so
    nothing is judged for it."""
    mode = resolve_rule_modes(os.environ).get(asked_check.RULE, RULE_SPECS[asked_check.RULE].mode)
    if not (mode != MODE_LOG and turn.has_transcript and budget.rule_open(asked_check.RULE) and not budget.exhausted
            and budget.judge_fits() and gave_up(turn)):
        return None
    judge = _make_asked_judge()
    asked = asked_check.judge_turn(judge, turn)
    _log_verify(state_dir, {
        "t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session_id or ""), "status": judge.status,
        "lines": len(asked_check.unverified_lines(turn)), "asked": None if asked is None else len(asked),
        "elapsed_sec": judge.elapsed,
    }, name="finish-hook-asked.jsonl")
    return asked


def _make_output_check_judge(model: str) -> OutputCheckJudge:
    return OutputCheckJudge(model=model) if model else OutputCheckJudge()


def _spawn_output_judge(job: Path) -> None:
    subprocess.Popen(
        [sys.executable, str(HOOK_SCRIPT), "--judge-output", str(job)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _judge_and_record(
    *, spec: dict[str, Any], answer: str, transcript_path: str, state_dir: Path | None, model: str,
    session_id: object, mode: str, injected: bool, block_count: int, judge: Any, cap: int = 1,
) -> PlanCheckOutcome:
    """Judges the answer against `spec`, writes `<transcript>.plan.output.json`
    and one finish-hook-plan-output.jsonl line, returns the block outcome.
    `block_count` is the output check's earlier blocks this turn, `cap` 0 once
    it may not block again."""
    form = spec["form"]
    answer, _ = strip_control_tags(answer or "")
    # A guidance document sets the answer form, so the plan's form limit does not apply.
    form_issue = None if spec.get("guidance") else form_violation(form, answer)
    verdict = judge(spec, answer)
    outcome = plan_output_outcome(verdict, form_issue, form, block_count=0, cap=cap)
    would_block = (
        outcome.reason is not None if mode == "block"
        else plan_output_outcome(verdict, form_issue, form, block_count=0, cap=max(cap, 1)).reason is not None
    )
    record: dict[str, Any] = {
        "t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session_id or ""),
        "model": getattr(judge, "model", model), "mode": mode, "injected": injected, "round": block_count + 1, "form":
        form, "form_issue": form_issue,
        "status": judge.status, "verdict": verdict, "would_block": would_block,
        "blocked": mode == "block" and outcome.reason is not None, "elapsed_sec": judge.elapsed,
    }
    with contextlib.suppress(OSError):
        Path(transcript_path + ".plan.output.json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    _log_verify(state_dir, record, name="finish-hook-plan-output.jsonl")
    return outcome


def _output_spec(transcript_path: str, turn: Turn) -> dict[str, Any] | None:
    if not plan_output_mode(os.environ) or not transcript_path or not turn.has_transcript:
        return None
    return _with_guidance(plan_output_spec(_read_plan(transcript_path)))


def _with_guidance(spec: dict[str, Any] | None) -> dict[str, Any] | None:
    """The spec with this turn's `when:` guidance, which outranks the plan's expected output."""
    entries = turn_guidance(os.environ)
    if spec is None or not entries:
        return spec
    return {**spec, "guidance": [e["name"] for e in entries], "guidance_detail": entries}


def _planned_output_reminder(transcript_path: str) -> str:
    if not transcript_path or not plan_gate_injected_path(transcript_path).exists():
        return ""
    spec = _with_guidance(plan_output_spec(_read_plan(transcript_path)))
    return output_reminder(spec) if spec else ""


def _output_mode() -> str:
    """The output check's mode; an inline mode falls back to "record" while its rule only records."""
    mode = plan_output_mode(os.environ)
    return "record" if mode and rule_observed("plan_output", resolve_rule_modes(os.environ)) else mode


def _run_plan_output_check(
    *, turn: Turn, transcript_path: str, state_dir: Path | None, budget: RewriteBudget, model: str, session_id: object,
) -> Finding | None:
    """The answer against the plan's output, inline: "block" judges with the
    model, "block_form" checks the form in code only. "record" judges after
    the decision in a detached process (`_spawn_output_record`). Never raises
    into the stop."""
    mode = _output_mode()
    spec = _output_spec(transcript_path, turn)
    if spec is None or mode == "record":
        return None
    base: dict[str, Any] = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session_id or ""), "mode": mode}
    log = "finish-hook-plan-output.jsonl"
    round_no = budget.by_rule.get("plan_output", 0)
    cap = 1 if budget.rule_open("plan_output") and not budget.exhausted else 0
    if mode == "block_form":
        return _form_block(spec, turn.answer, state_dir, base, log, round_no=round_no, cap=cap)
    if not budget.judge_fits():
        _log_verify(state_dir, {**base, "status": "skip_budget"}, name=log)
        return None
    outcome = _judge_and_record(
        spec=spec, answer=turn.answer, transcript_path=transcript_path, state_dir=state_dir, model=model,
        session_id=session_id, mode=mode, injected=plan_gate_injected_path(transcript_path).exists(),
        block_count=round_no, cap=cap, judge=_make_output_check_judge(""),
    )
    if outcome.reason is None:
        return None
    return Finding(name="plan_output", detail=outcome.reason, guidance=outcome.reason)


def _spawn_output_record(
    *, turn: Turn, transcript_path: str, state_dir: Path | None, model: str, session_id: object,
    decision: StopDecision,
) -> None:
    """record and block_form: the model judge runs detached on a draft no other
    check blocked, so it adds no Stop latency and records only shipped drafts."""
    if _output_mode() not in ("record", "block_form"):
        return
    if any(f.name != "plan_output" for f in decision.findings) and decision.action == "block":
        _log_verify(state_dir, {
            "t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session_id or ""),
            "mode": _output_mode(), "status": "skip_other_block",
        }, name="finish-hook-plan-output.jsonl")
        return
    spec = _output_spec(transcript_path, turn)
    if spec is None:
        return
    job = Path(transcript_path + ".plan.output.job.json")
    try:
        job.write_text(json.dumps({
            "spec": spec, "answer": turn.answer, "transcript": transcript_path, "model": model,
            "state_dir": str(state_dir) if state_dir is not None else "", "session": str(session_id or ""),
            "injected": plan_gate_injected_path(transcript_path).exists(),
        }, ensure_ascii=False), encoding="utf-8")
        _spawn_output_judge(job)
    except OSError:
        _log_verify(state_dir, {
            "t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session_id or ""), "status": "error:spawn",
        }, name="finish-hook-plan-output.jsonl")


def _form_block(
    spec: Mapping[str, Any], answer: str, state_dir: Path | None, base: dict[str, Any], log: str, *,
    round_no: int, cap: int,
) -> Finding | None:
    """block_form: the code-only form check, within the cap. No judge on the Stop path."""
    form = spec["form"]
    if form not in FORM_BLOCK_FORMS or spec.get("guidance"):
        return None
    body, _ = strip_control_tags(answer or "")
    outcome = plan_output_outcome(None, form_violation(form, body), form, block_count=0, cap=cap)
    if outcome.reason is None:
        return None
    _log_verify(state_dir, {**base, "status": "form_block", "form": form, "round": round_no + 1}, name=log)
    return Finding(name="plan_output", detail=outcome.reason, guidance=outcome.reason)


def _judge_output_job(job: Path) -> int:
    """Entry of the detached record-mode process."""
    try:
        data = json.loads(job.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    finally:
        job.unlink(missing_ok=True)
    with contextlib.suppress(Exception):
        state = str(data.get("state_dir") or "")
        _judge_and_record(
            spec=data["spec"], answer=str(data.get("answer") or ""), transcript_path=data["transcript"],
            state_dir=Path(state) if state else None, model=str(data.get("model") or ""),
            session_id=data.get("session"), mode="record", injected=bool(data.get("injected")), block_count=0,
            judge=_make_output_check_judge(""),
        )
    return 0


def _settled(job: Future[Any], fallback: Any) -> Any:
    """A judge thread's result; `fallback` if it raised, since no judge may block through failure."""
    try:
        return job.result()
    except Exception:  # noqa: BLE001 - never block the turn through failure
        return fallback


def _log_decision(
    state_dir: Path | None, session_id: object, turn: Turn, decision: StopDecision, budget: RewriteBudget,
    verifier: ModelClaimVerifier | None, model: str, elapsed: float,
) -> None:
    """One finish-hook-verify.jsonl line per Stop that blocked, ran the model
    verify, or had a "log" mode finding."""
    base = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session_id or "")}
    blocked_rules = [f.name for f in decision.findings] if decision.action == "block" else []
    blocker = next(iter(blocked_rules), None)
    spent = {"spent": budget.spent, "by_rule": dict(budget.by_rule)}
    verify_ran = verifier is not None and turn.has_transcript and needs_verification(turn.answer)
    if blocker is not None and not verify_ran:
        _log_verify(state_dir, {
            **base, "decision": decision.action, "finding": blocker, "blocked_rules": blocked_rules,
            "findings": [f.name for f in decision.findings], **spent,
        })
    if verifier is not None and verify_ran:
        status = "skip_flagged_or_budget" if verifier.status == "not_run" else verifier.status
        _log_verify(state_dir, {
            **base, "verify": status, "finding": blocker, "model": model, "decision": decision.action,
            "elapsed_sec": elapsed, "verify_sec": verifier.elapsed, "knowledge_chars": len(turn.knowledge),
            "findings": [f.detail for f in decision.findings if f.name == "verify"], **spent,
            **({"blocked_rules": blocked_rules} if blocked_rules else {}),
        })
    if decision.logged:
        _log_verify(state_dir, {
            **base, "decision": decision.action,
            "logged": [{"name": f.name, "detail": f.detail[:300]} for f in decision.logged],
        })


def _log_fixed_block(state_dir: Path | None, session_id: object, rule: str) -> None:
    """The record of a block raised outside the rule table."""
    _log_verify(state_dir, {
        "t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session_id or ""),
        "decision": "block", "blocked_rules": [rule],
    })


def _log_loosened_env(state_dir: Path | None, session_id: object) -> None:
    """Records the env overrides under which this Stop is reviewed more loosely than by default."""
    with contextlib.suppress(Exception):
        found = loosened(os.environ)
        if found:
            _log_verify(state_dir, {
                "t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session_id or ""), "env_loosened": found,
            })


def _log_evidence(
    state_dir: Path | None, payload: Mapping[str, Any], logged: Sequence[Finding],
    rows: Sequence[Mapping[str, object]], turn_key: str,
) -> None:
    """Records what the turn did beside a give-up or left-pending finding, for later labelling."""
    with contextlib.suppress(Exception):
        candidates = [f.name for f in logged if f.name in ("gave_up", "left_pending")]
        if candidates:
            session_id = payload.get("session_id")
            found = turn_evidence(rows, str(payload.get("transcript_path") or ""))
            _log_verify(state_dir, {
                "t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session_id or ""),
                "candidates": candidates, **found, "turn": found["turn"] or turn_key,
            })


def _record_ledger(state_dir: Path | None, session_id: object, answer: str) -> None:
    """The shipped answer's open items become the next turn's ledger. An
    `[[ASK]]` answer waits on an approval the owner gives, so it leaves none."""
    with contextlib.suppress(Exception):
        items = () if pending_ledger.has_ask(answer) else pending_ledger.extract(answer)
        pending_ledger.write(state_dir, session_id, items)


def _spawn_left_judge(state_dir: Path | None, session_id: object, answer: str, model: str) -> None:
    """Detached model judge for an owner turn the in-line verify skipped:
    no Stop latency, its finding reaches the next turn through the ledger."""
    if state_dir is None or not answer.strip():
        return
    with contextlib.suppress(Exception):
        job = state_dir / f"pending-judge-{time.time_ns()}.json"
        job.write_text(json.dumps({
            "state_dir": str(state_dir), "session": str(session_id or ""), "answer": answer, "model": model,
        }, ensure_ascii=False), encoding="utf-8")
        subprocess.Popen(
            [sys.executable, str(HOOK_SCRIPT), "--judge-left", str(job)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def _judge_left_job(job: Path, *, verifier: Any = None) -> int:
    """Entry of the detached left-work judge: merges its finding into the ledger."""
    try:
        data = json.loads(job.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    finally:
        job.unlink(missing_ok=True)
    with contextlib.suppress(Exception):
        state_dir = Path(data["state_dir"])
        session = data.get("session")
        judge = verifier or ModelClaimVerifier(model=str(data.get("model") or "sonnet"), left_only=True)
        judge(str(data.get("answer") or ""), "")
        _log_verify(state_dir, {
            "t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session or ""), "status": judge.status,
            "left": judge.left, "elapsed_sec": judge.elapsed,
        }, name="finish-hook-left-judge.jsonl")
        if judge.left:
            merged = tuple(dict.fromkeys((*pending_ledger.read(state_dir, session), *judge.left)))
            pending_ledger.write(state_dir, session, merged[: pending_ledger.MAX_ITEMS])
    return 0


def _observed_checks(transcript_path: str) -> list[dict[str, str]]:
    """The plan's checks while the plan check only records, for the detached judge."""
    if not (transcript_path and plan_check_enabled(os.environ)
            and rule_observed("plan_check", resolve_rule_modes(os.environ))):
        return []
    return plan_checks(_read_plan(transcript_path))


def _observed_job(
    turn: Turn, checks: list[dict[str, str]], *, model: str, session_id: object, verify: bool,
) -> dict[str, Any] | None:
    """What the detached judge needs for the rules that only record, or None when none applies."""
    if not turn.has_transcript:
        return None
    verify = verify and needs_verification(turn.answer)
    if not (verify or checks):
        return None
    ask_left = verify and turn.is_owner_turn and not turn.feedback
    return {
        "session": str(session_id or ""), "model": model, "answer": turn.answer, "evidence": _turn_evidence(turn),
        "verify": verify, "ask_left": ask_left, "checks": checks,
        "ledger": ask_left and pending_ledger.enabled() and not pending_ledger.has_ask(turn.answer),
    }


def _spawn_observed_judge(state_dir: Path | None, job: Mapping[str, Any]) -> None:
    if state_dir is None:
        return
    with contextlib.suppress(Exception):
        state_dir.mkdir(parents=True, exist_ok=True)
        path = state_dir / f"observed-judge-{time.time_ns()}.json"
        # The evidence carries tool output, so only this user may read it.
        path.touch(mode=0o600)
        path.write_text(json.dumps({**job, "state_dir": str(state_dir)}, ensure_ascii=False), encoding="utf-8")
        subprocess.Popen(
            [sys.executable, str(HOOK_SCRIPT), "--judge-observed", str(path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def _judge_observed_job(job: Path, *, verifier: Any = None, plan_judge: Any = None) -> int:
    """Entry of the detached judge for rules that only record: logs its findings, blocks nothing."""
    try:
        data = json.loads(job.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    finally:
        job.unlink(missing_ok=True)
    with contextlib.suppress(Exception):
        state_dir, session, model = Path(data["state_dir"]), data["session"], data["model"]
        answer, evidence = data["answer"], data["evidence"]
        base = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": session}
        found: list[tuple[str, str]] = []
        if data["verify"]:
            judge = verifier or ModelClaimVerifier(model=model, ask_left=data["ask_left"])
            claims = judge(answer, evidence)
            _log_verify(state_dir, {
                **base, "verify": judge.status, "model": model, "decision": "allow", "observed": True,
                "verify_sec": judge.elapsed, "findings": claims,
            })
            if claims:
                found.append(("verify", " | ".join(claims)))
            if judge.left and not handed_off(answer):
                found.append(("left_model", " | ".join(judge.left)))
            if judge.left and data["ledger"]:
                merged = tuple(dict.fromkeys((*pending_ledger.read(state_dir, session), *judge.left)))
                pending_ledger.write(state_dir, session, merged[: pending_ledger.MAX_ITEMS])
        if data["checks"]:
            checker = plan_judge or _make_plan_check_judge(model)
            results = checker(data["checks"], answer, evidence)
            reason = plan_check_outcome(results or [], prior_keys=frozenset(), block_count=0, cap=1).reason
            _log_verify(state_dir, {
                **base, "model": model, "checks": len(data["checks"]), "status": checker.status, "blocked": False,
                "would_block": reason is not None, "results": results or [], "elapsed_sec": checker.elapsed,
            }, name="finish-hook-plan-check.jsonl")
            if reason:
                found.append(("plan_check", reason))
        if found:
            _log_verify(state_dir, {
                **base, "decision": "allow", "logged": [{"name": n, "detail": d[:300]} for n, d in found],
            })
    return 0


def _is_recipient_retry_turn(rows: Sequence[Mapping[str, Any]]) -> bool:
    """True when the latest non-meta text input is the missing-recipient
    reprompt. That rerun runs with every tool forbidden and only its tag is
    used (pipeline._retry_recipient_tag), so a claim check there has no
    evidence to read and blocks the whole body."""
    head = missing_recipient_prompt().split("\n", 1)[0][:40]
    for entry in reversed(rows):
        if entry.get("type") != "user" or entry.get("isMeta") or hookkit.is_teammate_message(entry):
            continue
        message = entry.get("message")
        content = message.get("content") if isinstance(message, Mapping) else None
        if isinstance(content, list):
            texts = [b.get("text") for b in content if isinstance(b, Mapping) and b.get("type") == "text"]
            if not texts:
                continue
            content = str(texts[0] or "")
        if not isinstance(content, str):
            continue
        if content.lstrip().startswith("Stop hook feedback"):
            continue
        return content.lstrip().startswith(head)
    return False


def _record_shipped_ledger(
    payload: Mapping[str, Any], turn: Turn, state_dir: Path | None, verify_model: str, *, left_settled: bool,
) -> None:
    """Ledger the shipped owner answer and spawn the left-item judge when neither the inline
    verifier nor the detached observed judge settles that question (`left_settled`).

    A feedback reply works on nothing, so the earlier open items stay as they are."""
    if turn.feedback or not (turn.is_owner_turn and turn.has_transcript and pending_ledger.enabled()):
        return
    session_id = payload.get("session_id")
    shipped = payload.get("last_assistant_message") or turn.answer or ""
    _record_ledger(state_dir, session_id, shipped)
    if not left_settled and not pending_ledger.has_ask(shipped):
        _spawn_left_judge(state_dir, session_id, shipped, verify_model)


def _lite_skips_review(transcript_path: str, turn: Turn) -> bool:
    """Record the lite row; true when an unpromoted lite turn skips the finish review."""
    _record_lite_shadow(transcript_path, turn)
    plan = _plan_or_none(transcript_path)
    return lite.path_open(plan) and lite.is_lite(plan)


def _change_block(transcript_path: str, turn: Turn, cwd: str) -> dict[str, str]:
    """The one fixed block of a single-change turn that edited its target without re-reading and parsing it."""
    plan = _plan_or_none(transcript_path)
    target = lite_change.change_target(plan)
    if target is None or not lite_change.unverified(turn.tool_calls, target, cwd):
        return {}
    try:
        flag = os.open(transcript_path + ".lite-change.blocked", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return {}
    os.close(flag)
    return {"decision": "block", "reason": lite_change.BLOCK_REASON}


def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[1] == "--judge-output":
        return _judge_output_job(Path(argv[2]))
    if len(argv) >= 3 and argv[1] == "--judge-left":
        return _judge_left_job(Path(argv[2]))
    if len(argv) >= 3 and argv[1] == "--judge-observed":
        return _judge_observed_job(Path(argv[2]))
    try:
        payload = json.load(sys.stdin)
    except Exception:  # noqa: BLE001 - never block the turn through failure
        return 0
    outcome = OUTCOME_ALLOW
    try:
        result, outcome = _review_stop(payload)
        # Before the print: the driver may read the verdict as soon as it lands.
        with contextlib.suppress(Exception):
            record_outcome(payload, outcome)
        if result:
            print(json.dumps(result, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - never block the turn through failure
        with contextlib.suppress(Exception):
            record_outcome(payload, OUTCOME_ALLOW)
    return 0


def _review_stop(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """The hook JSON to print ({} to allow) and the outcome to record for this Stop."""
    session_id = payload.get("session_id")
    transcript_path = payload.get("transcript_path") or ""
    rows = hookkit.read_records(transcript_path, tail_bytes=None) if transcript_path else []
    if rows and _is_recipient_retry_turn(rows):
        return {}, OUTCOME_ALLOW
    this_turn_rows = hookkit.rows_since_human_input(rows) if rows else []
    if hookkit.teammates_pending(this_turn_rows, payload.get("background_tasks")):
        return {}, OUTCOME_DEFER
    turn = turn_from_transcript_rows(
        rows,
        last_assistant_message=payload.get("last_assistant_message"),
        is_advisor_channel=resolve_advisor_channel(os.environ),
        advisor_model_hint=resolve_advisor_model_hint(os.environ),
        is_code_first_channel=resolve_code_first_channel(os.environ),
        is_owner_turn=resolve_owner_turn(os.environ),
    )
    # The knowledge files this turn's system prompt carried, as the
    # engine runner wrote them (KNOWLEDGE_FILE_ENV). verify reads them as
    # evidence alongside the tool results.
    knowledge = read_knowledge_file(os.environ)
    if knowledge:
        turn = replace(turn, knowledge=knowledge)

    state_dir = _state_dir(payload)
    _log_loosened_env(state_dir, session_id)
    turn = replace(
        turn,
        short_call=short_call(os.environ),
        feedback=feedback_turn(os.environ),
        is_full_authority=(os.environ.get("TURN_TIER") or "").strip() == "owner_trusted",
        plan_retried=bool(transcript_path) and plan_gate_injected_path(transcript_path).exists()
        and plan_retried(_read_plan(transcript_path), turn.tool_calls),
        pending_ledger=(
            pending_ledger.read(state_dir, session_id)
            if turn.is_owner_turn and pending_ledger.enabled() else ()
        ),
    )
    if _lite_skips_review(transcript_path, turn):
        block = _change_block(transcript_path, turn, str(payload.get("cwd") or ""))
        if block:
            _log_fixed_block(state_dir, session_id, "lite_change")
        return block, OUTCOME_BLOCK if block else OUTCOME_ALLOW
    if reason := plan_prestart.late_change_block(transcript_path):
        _log_fixed_block(state_dir, session_id, "late_change")
        return {"decision": "block", "reason": reason}, OUTCOME_BLOCK
    budget_path = _budget_path(state_dir, _turn_key(session_id, this_turn_rows)) if state_dir else None
    state = _read_state(budget_path)
    budget = _budget_from(state, os.environ)
    prior_flagged = frozenset(_strings(state.get("flagged")))
    prior_drafts = _strings(state.get("drafts"))

    verify_on, verify_model = resolve_verify_settings(os.environ)
    ask_left = turn.is_owner_turn and not turn.feedback
    modes = resolve_rule_modes(os.environ)
    verify_later = verify_on and rule_observed("verify", modes) and rule_observed("left_model", modes)
    verifier = ModelClaimVerifier(model=verify_model, ask_left=ask_left) if verify_on and not verify_later else None
    # The figurative corrector runs on this same draft while the judges run.
    figurative = None
    with contextlib.suppress(Exception):
        figurative = Precompute.start(
            payload.get("last_assistant_message") or turn.answer or "", os.environ,
        )
    judge_args: dict[str, Any] = {
        "turn": turn, "transcript_path": transcript_path, "state_dir": state_dir, "budget": budget,
        "model": verify_model, "session_id": session_id,
    }
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=3) as pool:
        plan_job = pool.submit(
            _run_plan_check, **judge_args, prior_keys=frozenset(_strings(state.get("plan_keys"))),
        )
        output_job = pool.submit(_run_plan_output_check, **judge_args)
        asked_job = pool.submit(
            _run_asked_check, turn=turn, state_dir=state_dir, budget=budget, session_id=session_id,
        )
        findings = review(
            turn, budget=budget, claim_verifier=verifier, prior_flagged=prior_flagged, prior_drafts=prior_drafts,
        ) if turn.has_transcript else []
        elapsed = round(time.monotonic() - started, 1)
        plan_finding, plan_keys = _settled(plan_job, (None, frozenset()))
        output_finding = _settled(output_job, None)
        findings = asked_check.narrow(findings, _settled(asked_job, None))
    if verify_later:
        # Without a verifier the table falls back to its number heuristic; the detached judge replaces it.
        findings = [f for f in findings if f.name != "verify"]
    extra = [f for f in (plan_finding, output_finding) if f is not None]
    final = settle([*findings, *extra], budget=budget, modes=modes)
    _spawn_output_record(
        turn=turn, transcript_path=transcript_path, state_dir=state_dir, model=verify_model,
        session_id=session_id, decision=final,
    )
    figurative_log: dict[str, Any] = {}
    if figurative is not None:
        # A blocked draft's check keeps running detached: the rewrite
        # carries most of its lines, so the next Stop reuses it.
        figurative_log = {"figurative": "left_running" if figurative.started else "no_new_lines"}
        if final.action != "block":
            waited = time.monotonic()
            with contextlib.suppress(Exception):
                record = figurative.finish()
                figurative_log = {
                    "figurative": "written" if record else "no_verdict",
                    "new_lines": figurative.started,
                    "figurative_sec": (record or {}).get("elapsed_sec"),
                    "figurative_wait_sec": round(time.monotonic() - waited, 1),
                }
        _log_verify(state_dir, {
            "t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session_id or ""),
            "decision": final.action, "decide_sec": elapsed, **figurative_log,
        }, name="finish-hook-figurative.jsonl")
    if final.action == "block" and budget_path is not None:
        _write_state(budget_path, _next_state(state, budget, final, turn.answer, plan_keys))
    _log_decision(state_dir, session_id, turn, final, budget, verifier, verify_model, elapsed)
    answered = {**payload, "last_assistant_message": turn.answer}
    _log_evidence(state_dir, answered, final.logged, rows, _turn_key(session_id, this_turn_rows))

    if final.action != "block":
        job = _observed_job(
            turn, _observed_checks(transcript_path), model=verify_model, session_id=session_id, verify=verify_later,
        )
        verified = verifier is not None and verifier.status == "ok"
        _record_shipped_ledger(
            payload, turn, state_dir, verify_model, left_settled=verified or bool(job and job["ask_left"]),
        )
        if job is not None:
            _spawn_observed_judge(state_dir, job)
    result = final.to_hook_json()
    if result:
        notes = (_planned_output_reminder(transcript_path), _capped_note(transcript_path))
        result["reason"] = " ".join(filter(None, (result["reason"], *notes)))
    return result, OUTCOME_BLOCK if final.action == "block" else OUTCOME_ALLOW


if __name__ == "__main__":
    sys.exit(main(sys.argv))
