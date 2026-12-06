"""Stop hook entry script: wires guard/finish_review.py's judgments into
Claude Code's Stop event.

This is the wiring finish_review.py's module docstring asks for: read
the hook JSON from stdin, build a `Turn` from the transcript, resolve how
much turn budget is left, look up (and persist) how many times this same
turn has already been blocked, call `decide()`, and print the result.

Per-turn block counting: the counter file is keyed by session_id plus the first
row's `uuid` (falling back to its `timestamp`) of the rows since the last
real human message, i.e. a key that changes once a new turn starts -- so a
turn that gets released or allowed does not leave a stale block_count >= 2
behind for the next turn in the same session. The counter directory is
FINISH_HOOK_STATE_DIR when set, otherwise the transcript file's own
directory (the nearest thing to "next to wherever this session's working
files already are" without this repo inventing a state-dir convention of
its own -- see finish_review.py's docstring on that point). If neither
resolves to a writable place, block_count is just read as 0 every time:
the Stop hook still works, it only loses the "give up after two blocks"
backstop within a single turn.

Unlike the PreToolUse guards in guard/pretool/, this module imports
guard.finish_review -- allowed because, per finish_review.py's docstring,
the Stop hook runs through the bot's own sys.executable, which (unlike the
restricted *environment* claude's subprocess gets) still resolves its own
installed site-packages, slack_cli_agent included.

Never blocks a turn through failure: any exception here is swallowed and
nothing is printed, same as a `decide()` result of "allow" would do.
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
from dataclasses import replace
from pathlib import Path
from typing import Any

from slack_cli_agent.core.markers import missing_recipient_prompt, strip_control_tags
from slack_cli_agent.guard import pending_ledger
from slack_cli_agent.guard.figurative import Precompute
from slack_cli_agent.guard.finish_review import (
    FORM_BLOCK_FORMS,
    PLAN_CHECK_TIMEOUT,
    Finding,
    ModelClaimVerifier,
    OutputCheckJudge,
    PlanCheckJudge,
    PlanCheckOutcome,
    StopDecision,
    Turn,
    _turn_evidence,
    decide,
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
    resolve_plan_check_max_blocks,
    resolve_verify_max_blocks,
    resolve_verify_settings,
    rows_since_last_human_input,
    time_left,
    turn_from_transcript_rows,
    verify_claim_keys,
)
from slack_cli_agent.guard.pretool.plan_gate import injected_path as plan_gate_injected_path

#: For the engine adapter that builds the hook command.
HOOK_SCRIPT = Path(__file__).resolve()


def _read_transcript_rows(transcript_path: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with open(transcript_path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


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


def _count_path(state_dir: Path, key: str) -> Path:
    return state_dir / f"finish-hook-{key}.count"


def _verify_count_path(state_dir: Path, key: str) -> Path:
    return state_dir / f"finish-hook-{key}.verify.count"


def _record_verify_block(path: Path | None, decision: StopDecision, verify_count: int) -> None:
    """Counts the blocks the model verify made, apart from other judgments'."""
    if path is None or decision.action != "block":
        return
    if any(f.name == "verify" for f in decision.findings):
        _write_count(path, verify_count + 1)


def _flagged_path(state_dir: Path, key: str) -> Path:
    return state_dir / f"finish-hook-{key}.flagged.json"


def _drafts_path(state_dir: Path, key: str) -> Path:
    return state_dir / f"finish-hook-{key}.drafts.json"


def _read_drafts(path: Path | None) -> tuple[str, ...]:
    if path is None:
        return ()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - missing or bad file means no earlier draft
        return ()
    return tuple(str(v) for v in value) if isinstance(value, list) else ()


def _write_drafts(path: Path, drafts: tuple[str, ...]) -> None:
    with contextlib.suppress(OSError):
        path.write_text(json.dumps(list(drafts), ensure_ascii=False), encoding="utf-8")


def _read_flagged(path: Path | None) -> frozenset[str]:
    if path is None:
        return frozenset()
    try:
        return frozenset(json.loads(path.read_text(encoding="utf-8")))
    except Exception:  # noqa: BLE001 - missing or bad file means nothing flagged yet
        return frozenset()


def _write_flagged(path: Path, keys: frozenset[str]) -> None:
    try:
        path.write_text(json.dumps(sorted(keys), ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _read_count(path: Path) -> int:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def _write_count(path: Path, value: int) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(value), encoding="utf-8")
    except OSError:
        pass


def _log_verify(state_dir: Path | None, record: dict[str, Any],
                name: str = "finish-hook-verify.jsonl") -> None:
    """Appends one verify record (status, findings, decision) so a skipped
    or failed model check is visible afterwards instead of silent."""
    if state_dir is None:
        return
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        with open(state_dir / name, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _make_plan_check_judge(model: str) -> PlanCheckJudge:
    return PlanCheckJudge(model=model)


def _plan_check_state(state_dir: Path, key: str) -> tuple[Path, Path]:
    return state_dir / f"finish-hook-{key}.plancheck.count", state_dir / f"finish-hook-{key}.plancheck.keys.json"


def _run_plan_check(
    *, turn: Turn, transcript_path: str, state_dir: Path | None, key: str, decision: StopDecision,
    seconds_left: float | None, model: str, session_id: object,
) -> StopDecision | None:
    """The answer against the plan's checks. A block decision, or None to
    leave `decision` as it is. Never raises into the stop."""
    if not plan_check_enabled(os.environ) or not transcript_path or not turn.has_transcript:
        return None
    try:
        plan = json.loads(Path(transcript_path + ".plan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    checks = plan_checks(plan)
    if not checks:
        return None
    record: dict[str, Any] = {
        "t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session_id or ""), "model": model,
        "checks": len(checks),
    }
    count_path = keys_path = None
    block_count, prior = 0, frozenset[str]()
    if state_dir is not None:
        count_path, keys_path = _plan_check_state(state_dir, key)
        block_count, prior = _read_count(count_path), _read_flagged(keys_path)
    record["round"] = block_count + 1
    if decision.action != "allow":
        _log_verify(state_dir, {**record, "status": "skip_other_block"}, name="finish-hook-plan-check.jsonl")
        return None
    if seconds_left is not None and seconds_left <= 240 + PLAN_CHECK_TIMEOUT:
        _log_verify(state_dir, {**record, "status": "skip_budget"}, name="finish-hook-plan-check.jsonl")
        return None
    judge = _make_plan_check_judge(model)
    results = judge(checks, turn.answer, _turn_evidence(turn))
    outcome = (
        plan_check_outcome(
            results, prior_keys=prior, block_count=block_count, cap=resolve_plan_check_max_blocks(os.environ),
        )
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
    if not blocked or outcome.reason is None:
        return None
    if count_path is not None and keys_path is not None:
        _write_count(count_path, block_count + 1)
        _write_flagged(keys_path, prior | outcome.keys)
    return StopDecision(
        action="block",
        findings=(Finding(name="plan_check", detail=outcome.reason, guidance=outcome.reason),),
    )


def _make_output_check_judge(model: str) -> OutputCheckJudge:
    return OutputCheckJudge(model=model) if model else OutputCheckJudge()


def _spawn_output_judge(job: Path) -> None:
    subprocess.Popen(
        [sys.executable, str(HOOK_SCRIPT), "--judge-output", str(job)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _output_state(state_dir: Path, key: str) -> Path:
    return state_dir / f"finish-hook-{key}.planoutput.count"


def _judge_and_record(
    *, spec: dict[str, Any], answer: str, transcript_path: str, state_dir: Path | None, model: str,
    session_id: object, mode: str, injected: bool, block_count: int, judge: Any,
) -> PlanCheckOutcome:
    """Judges the answer against `spec`, writes `<transcript>.plan.output.json`
    and one finish-hook-plan-output.jsonl line, returns the block outcome."""
    form = spec["form"]
    answer, _ = strip_control_tags(answer or "")
    form_issue = form_violation(form, answer)
    verdict = judge(spec, answer)
    cap = resolve_plan_check_max_blocks(os.environ)
    outcome = plan_output_outcome(verdict, form_issue, form, block_count=block_count, cap=cap)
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


def _run_plan_output_check(
    *, turn: Turn, transcript_path: str, state_dir: Path | None, key: str, decision: StopDecision,
    seconds_left: float | None, model: str, session_id: object,
) -> StopDecision | None:
    """The answer against the plan's output. "record" hands the
    judging to a detached process (no Stop latency), "block" judges inline and
    blocks within the cap. Never raises into the stop."""
    mode = plan_output_mode(os.environ)
    if not mode or not transcript_path or not turn.has_transcript:
        return None
    try:
        plan = json.loads(Path(transcript_path + ".plan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    spec = plan_output_spec(plan)
    if spec is None:
        return None
    base: dict[str, Any] = {
        "t": time.strftime("%Y-%m-%d %H:%M:%S"), "session": str(session_id or ""), "mode": mode,
    }
    log = "finish-hook-plan-output.jsonl"
    if decision.action != "allow":
        _log_verify(state_dir, {**base, "status": "skip_other_block"}, name=log)
        return None
    injected = plan_gate_injected_path(transcript_path).exists()
    if mode in ("record", "block_form"):
        job = Path(transcript_path + ".plan.output.job.json")
        try:
            job.write_text(json.dumps({
                "spec": spec, "answer": turn.answer, "transcript": transcript_path, "model": model,
                "state_dir": str(state_dir) if state_dir is not None else "", "session": str(session_id or ""),
                "injected": injected,
            }, ensure_ascii=False), encoding="utf-8")
            _spawn_output_judge(job)
        except OSError:
            _log_verify(state_dir, {**base, "status": "error:spawn"}, name=log)
        if mode == "record":
            return None
        return _form_block(spec, turn.answer, state_dir, key, base, log)
    if seconds_left is not None and seconds_left <= 240 + PLAN_CHECK_TIMEOUT:
        _log_verify(state_dir, {**base, "status": "skip_budget"}, name=log)
        return None
    count_path = _output_state(state_dir, key) if state_dir is not None else None
    block_count = _read_count(count_path) if count_path is not None else 0
    outcome = _judge_and_record(
        spec=spec, answer=turn.answer, transcript_path=transcript_path, state_dir=state_dir, model=model,
        session_id=session_id, mode=mode, injected=injected, block_count=block_count,
        judge=_make_output_check_judge(""),
    )
    if outcome.reason is None:
        return None
    if count_path is not None:
        _write_count(count_path, block_count + 1)
    return StopDecision(
        action="block", findings=(Finding(name="plan_output", detail=outcome.reason, guidance=outcome.reason),),
    )


def _form_block(
    spec: Mapping[str, Any], answer: str, state_dir: Path | None, key: str, base: dict[str, Any], log: str,
) -> StopDecision | None:
    """block_form: the code-only form check blocks inline, within the cap. No judge on the Stop path."""
    form = spec["form"]
    if form not in FORM_BLOCK_FORMS:
        return None
    count_path = _output_state(state_dir, key) if state_dir is not None else None
    block_count = _read_count(count_path) if count_path is not None else 0
    body, _ = strip_control_tags(answer or "")
    outcome = plan_output_outcome(
        None, form_violation(form, body), form, block_count=block_count, cap=resolve_plan_check_max_blocks(os.environ),
    )
    if outcome.reason is None:
        return None
    if count_path is not None:
        _write_count(count_path, block_count + 1)
    _log_verify(state_dir, {**base, "status": "form_block", "form": form, "round": block_count + 1}, name=log)
    return StopDecision(
        action="block", findings=(Finding(name="plan_output", detail=outcome.reason, guidance=outcome.reason),),
    )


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


def _is_recipient_retry_turn(rows: Sequence[Mapping[str, Any]]) -> bool:
    """True when the latest non-meta text input is the missing-recipient
    reprompt. That rerun runs with every tool forbidden and only its tag is
    used (pipeline._retry_recipient_tag), so a claim check there has no
    evidence to read and blocks the whole body."""
    head = missing_recipient_prompt().split("\n", 1)[0][:40]
    for entry in reversed(rows):
        if entry.get("type") != "user" or entry.get("isMeta"):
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


def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[1] == "--judge-output":
        return _judge_output_job(Path(argv[2]))
    if len(argv) >= 3 and argv[1] == "--judge-left":
        return _judge_left_job(Path(argv[2]))
    try:
        payload = json.load(sys.stdin)
    except Exception:  # noqa: BLE001 - never block the turn through failure
        return 0
    try:
        session_id = payload.get("session_id")
        transcript_path = payload.get("transcript_path") or ""
        rows = _read_transcript_rows(transcript_path) if transcript_path else []
        if rows and _is_recipient_retry_turn(rows):
            return 0
        this_turn_rows = rows_since_last_human_input(rows) if rows else []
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
        turn = replace(
            turn,
            is_full_authority=(os.environ.get("TURN_TIER") or "").strip() == "owner_trusted",
            pending_ledger=(
                pending_ledger.read(state_dir, session_id)
                if turn.is_owner_turn and pending_ledger.enabled() else ()
            ),
        )
        block_count = 0
        verify_block_count = 0
        count_path: Path | None = None
        verify_count_path: Path | None = None
        flagged_path: Path | None = None
        drafts_path: Path | None = None
        if state_dir is not None:
            key = _turn_key(session_id, this_turn_rows)
            count_path = _count_path(state_dir, key)
            flagged_path = _flagged_path(state_dir, key)
            drafts_path = _drafts_path(state_dir, key)
            block_count = _read_count(count_path)
            verify_count_path = _verify_count_path(state_dir, key)
            verify_block_count = _read_count(verify_count_path)
        prior_flagged = _read_flagged(flagged_path)
        prior_drafts = _read_drafts(drafts_path)

        seconds_left = time_left(os.environ)
        verify_on, verify_model = resolve_verify_settings(os.environ)
        verifier = ModelClaimVerifier(model=verify_model, ask_left=turn.is_owner_turn) if verify_on else None
        # The figurative corrector runs on this same draft while decide()
        # (mostly the model verify) runs.
        figurative = None
        with contextlib.suppress(Exception):
            figurative = Precompute.start(
                payload.get("last_assistant_message") or turn.answer or "", os.environ,
            )
        started = time.monotonic()
        decision = decide(
            turn, block_count=block_count, seconds_left=seconds_left, claim_verifier=verifier,
            prior_flagged=prior_flagged,
            verify_hard_max_blocks=resolve_verify_max_blocks(os.environ),
            prior_drafts=prior_drafts, verify_block_count=verify_block_count,
        )
        elapsed = round(time.monotonic() - started, 1)
        final = decision
        if state_dir is not None or transcript_path:
            plan_args: dict[str, Any] = {
                "turn": turn, "transcript_path": transcript_path, "state_dir": state_dir,
                "key": _turn_key(session_id, this_turn_rows), "decision": decision,
                "seconds_left": seconds_left, "model": verify_model, "session_id": session_id,
            }
            plan_decision = _run_plan_check(**plan_args) or _run_plan_output_check(**plan_args)
            final = plan_decision or decision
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
        if final.findings:
            # audit 에는 차단 건수만 남아서 어느 판정이 턴을 되돌렸는지 알 수
            # 없었다. 이름을 남겨 다음 지연 조사가 대상을 고를 수 있게 한다.
            # 줄이 없는 턴 = 어떤 판정도 지적하지 않은 턴이다. 파일이 안 커지는
            # 것을 고장으로 읽지 않는다. 이 코드가 돌았는지는 차단된 턴 뒤에
            # 줄이 생기는지로 확인한다 — names 가 빈 줄이 나오면 그것이 결함이다.
            # 특정 이름이 늘면 그 판정의 조건을 먼저 본다.
            _log_verify(state_dir, {
                "t": time.strftime("%Y-%m-%d %H:%M:%S"),
                "session": str(session_id or ""),
                "decision": final.action,
                "names": [f.name for f in final.findings],
                "block_count": block_count,
                "decide_sec": elapsed,
            }, name="finish-hook-blocks.jsonl")
        if decision.action == "block" and count_path is not None:
            _write_count(count_path, block_count + 1)
            _record_verify_block(verify_count_path, decision, verify_block_count)
            if flagged_path is not None:
                _write_flagged(flagged_path, prior_flagged | verify_claim_keys(decision))
            if drafts_path is not None:
                _write_drafts(drafts_path, (*prior_drafts, draft_key(turn.answer)))
        blocker = next((f.name for f in decision.findings), None) if decision.action == "block" else None
        verify_ran = verifier is not None and turn.has_transcript and needs_verification(turn.answer)
        if blocker is not None and blocker != "verify" and not verify_ran:
            _log_verify(state_dir, {
                "t": time.strftime("%Y-%m-%d %H:%M:%S"),
                "session": str(session_id or ""),
                "decision": decision.action,
                "finding": blocker,
                "block_count": block_count,
            })
        if verifier is not None and verify_ran:
            status = verifier.status
            if status == "not_run":
                status = "skip_flagged_or_budget"
            _log_verify(state_dir, {
                "t": time.strftime("%Y-%m-%d %H:%M:%S"),
                "session": str(session_id or ""),
                "verify": status,
                "finding": blocker,
                "model": verify_model,
                "decision": decision.action,
                "elapsed_sec": elapsed,
                "verify_sec": verifier.elapsed,
                "knowledge_chars": len(turn.knowledge),
                "findings": [f.detail for f in decision.findings if f.name == "verify"],
                "block_count": block_count,
                "verify_block_count": verify_block_count,
            })

        if (
            final.action != "block" and turn.is_owner_turn and turn.has_transcript
            and pending_ledger.enabled()
        ):
            shipped = payload.get("last_assistant_message") or turn.answer or ""
            _record_ledger(state_dir, session_id, shipped)
            if (verifier is None or verifier.status != "ok") and not pending_ledger.has_ask(shipped):
                _spawn_left_judge(state_dir, session_id, shipped, verify_model)
        result = final.to_hook_json()
        if result:
            print(json.dumps(result, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - never block the turn through failure
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
