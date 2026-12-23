"""Rule modes and the one per-turn rewrite budget of the finish-review Stop hook."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from slack_cli_agent.guard import finish_checks, finish_hook, finish_modes, review_rules
from slack_cli_agent.guard import finish_review as fr
from slack_cli_agent.guard.finish_review import Finding, RewriteBudget, ToolCall, Turn

pytestmark = pytest.mark.usefixtures("quality_rules_block")

OFFER_LINE = "같은 집계를 다른 기간으로도 돌려 볼 수 있어요."
OFFER_ANSWER = "조회를 마쳤다.\n" + OFFER_LINE
LONG_CLAIM = "조회 결과 정산 건수는 1,234건이고 원인은 배치 지연이다. " * 12


def _claim_turn(answer: str = LONG_CLAIM, **kwargs) -> Turn:
    return Turn(answer=answer, tool_calls=(ToolCall(name="Bash", input={"command": "q"}, result="ok"),), **kwargs)


class _Verifier:
    def __init__(self, claims=("근거 없는 문장 (조회 없음)",), left=()):
        self.claims, self.left, self.calls = list(claims), list(left), 0

    def __call__(self, answer, evidence):
        self.calls += 1
        return self.claims


class TestRuleTable:
    def test_every_row_has_a_known_mode_and_a_resolvable_check(self):
        for spec in review_rules.RULES:
            assert spec.mode in review_rules.MODES
            assert spec.check is None or callable(getattr(fr, spec.check, getattr(finish_checks, spec.check, None)))

    def test_registry_is_the_table_in_order(self):
        assert list(fr.default_registry.rules()) == [s.name for s in review_rules.RULES if s.check]

    def test_registry_carries_table_mode_and_cap(self):
        rules = fr.default_registry.rules()
        assert rules["gave_up"].max_blocks == 1
        assert rules["offer"].mode == review_rules.MODE_BLOCK


class TestLogMode:
    def test_log_rule_finding_is_recorded_but_does_not_block(self):
        registry = fr.JudgmentRegistry()
        registry.register("new_rule", lambda turn: "hit", lambda hit: f"g {hit}", mode=review_rules.MODE_LOG)

        decision = fr.decide(Turn(answer="평범한 답"), registry=registry)

        assert decision.action == "allow"
        assert [f.name for f in decision.logged] == ["new_rule"]
        assert decision.to_hook_json() == {}

    def test_log_rule_does_not_ride_along_in_a_block(self):
        registry = fr.load_rules()
        registry.register("new_rule", lambda turn: "hit", lambda hit: "새 규칙 안내", mode=review_rules.MODE_LOG)

        decision = fr.decide(Turn(answer=OFFER_ANSWER), registry=registry)

        assert decision.action == "block"
        assert [f.name for f in decision.findings] == ["offer"]
        assert "새 규칙 안내" not in decision.to_hook_json()["reason"]
        assert [f.name for f in decision.logged] == ["new_rule"]

    def test_env_switches_a_table_rule_to_log(self):
        modes = finish_modes.resolve_rule_modes({
            finish_modes.QUALITY_MODE_ENV: "block", finish_modes.RULE_MODES_ENV: "offer=log, nonsense, deferred=bogus",
        })

        decision = fr.decide(Turn(answer=OFFER_ANSWER), modes=modes)

        assert modes == {"offer": review_rules.MODE_LOG}
        assert decision.action == "allow"
        assert [f.name for f in decision.logged] == ["offer"]


class TestFirstBlockCarriesEverything:
    def test_model_verify_runs_beside_a_cheap_finding_and_both_are_told_at_once(self):
        verifier = _Verifier()
        turn = _claim_turn(LONG_CLAIM + "\n" + OFFER_LINE)

        decision = fr.decide(turn, claim_verifier=verifier)

        assert verifier.calls == 1
        assert decision.action == "block"
        assert [f.name for f in decision.findings] == ["offer", "verify"]

    def test_extra_findings_join_the_same_block(self):
        plan = Finding(name="plan_check", detail="기준 A 미충족", guidance="기준 A 미충족")

        decision = fr.decide(Turn(answer=OFFER_ANSWER), extra=(plan,))

        assert [f.name for f in decision.findings] == ["offer", "plan_check"]
        assert "기준 A 미충족" in decision.to_hook_json()["reason"]


class TestBudget:
    def test_default_limit_is_two_rewrites_for_the_whole_turn(self):
        assert RewriteBudget().limit == fr.REWRITE_BUDGET == 2

    def test_spent_budget_releases_whatever_rule_fired(self):
        decision = fr.decide(Turn(answer=OFFER_ANSWER), budget=RewriteBudget(spent=2))

        assert decision.action == "release"

    def test_spent_budget_skips_the_model_judges(self):
        verifier = _Verifier()

        decision = fr.decide(_claim_turn(), claim_verifier=verifier, budget=RewriteBudget(spent=2))

        assert verifier.calls == 0 and decision.action == "allow"

    def test_rule_cap_drops_only_that_rule(self):
        turn = Turn(
            answer="스레드는 조회하지 못했다.\n" + OFFER_LINE,
            tool_calls=(ToolCall(name="Bash", input={"command": "q"}, result="ok"),),
        )
        budget = RewriteBudget(spent=1, by_rule={"gave_up": 1})

        decision = fr.decide(turn, budget=budget)

        assert decision.action == "block"
        assert [f.name for f in decision.findings] == ["offer"]

    def test_verify_cap_from_env_stops_the_model_call(self):
        verifier = _Verifier()
        caps = fr.resolve_rule_caps({fr.VERIFY_MAX_BLOCKS_ENV: "1"})
        budget = RewriteBudget(spent=1, by_rule={"verify": 1}, caps=caps)

        decision = fr.decide(_claim_turn(), claim_verifier=verifier, budget=budget)

        assert verifier.calls == 0 and decision.action == "allow"

    def test_one_deadline_reserve_for_every_model_judge(self):
        verifier = _Verifier()
        near = RewriteBudget(seconds_left=fr.RELEASE_SEC + fr.JUDGE_TIMEOUT)
        assert not near.judge_fits()
        assert RewriteBudget(seconds_left=fr.RELEASE_SEC + fr.JUDGE_TIMEOUT + 1).judge_fits()

        decision = fr.decide(_claim_turn(), claim_verifier=verifier, budget=near)

        assert verifier.calls == 0 and decision.action == "allow"

    def test_too_close_to_the_deadline_releases(self):
        decision = fr.decide(Turn(answer=OFFER_ANSWER), budget=RewriteBudget(seconds_left=10))

        assert decision.action == "release"

    def test_after_a_block_counts_the_turn_and_each_blocking_rule(self):
        turn = _claim_turn(LONG_CLAIM + "\n" + OFFER_LINE)
        decision = fr.decide(turn, claim_verifier=_Verifier())

        after = RewriteBudget().after(decision)

        assert after.spent == 1 and dict(after.by_rule) == {"offer": 1, "verify": 1}
        assert RewriteBudget().after(fr.StopDecision(action="allow")) == RewriteBudget()

    def test_resolve_budget_reads_the_limit_env(self):
        assert fr.resolve_rewrite_budget({fr.REWRITE_BUDGET_ENV: "3"}) == 3
        for raw in ("", "x", "-1"):
            assert fr.resolve_rewrite_budget({fr.REWRITE_BUDGET_ENV: raw}) == fr.REWRITE_BUDGET


def _transcript(tmp_path: Path, answer: str) -> Path:
    path = tmp_path / "t.jsonl"
    rows = [
        {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "배포하고 확인해줘"}},
        {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "tail log"}}]}},
        {"type": "user", "uuid": "u2", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "오류 없음"}]}},
        {"type": "assistant", "uuid": "a2", "message": {"role": "assistant", "content": [
            {"type": "text", "text": answer}]}},
    ]
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    Path(str(path) + ".plan.json").write_text(json.dumps(
        {"status": "ok", "type": "short", "checks": [{"what": "건수가 12건이다", "how": "조회"}]}, ensure_ascii=False,
    ), encoding="utf-8")
    return path


class _PlanJudge:
    def __init__(self):
        self.status, self.elapsed, self.calls = "ok", 0.1, 0

    def __call__(self, checks, answer, evidence):
        self.calls += 1
        return [{"what": "건수가 12건이다", "verdict": fr.VERDICT_UNMET, "basis": "x", "marked_unconfirmed": False}]


def _run(monkeypatch, tmp_path, transcript, judge, answer, env=()):
    for name in (
        fr.PLAN_CHECK_MAX_BLOCKS_ENV, fr.REWRITE_BUDGET_ENV, finish_modes.RULE_MODES_ENV, fr.PLAN_OUTPUT_CHECK_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(fr.PLAN_CHECK_ENV, "1")
    monkeypatch.setenv("SCA_FINISH_VERIFY", "0")
    monkeypatch.setenv("FINISH_HOOK_STATE_DIR", str(tmp_path / "state"))
    for key, value in env:
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(finish_hook, "_make_plan_check_judge", lambda model: judge)
    payload = {"session_id": "s", "transcript_path": str(transcript), "last_assistant_message": answer}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    finish_hook.main(["x"])
    text = out.getvalue().strip()
    return json.loads(text) if text else {}


class TestHookBudget:
    def test_plan_check_joins_the_first_block_with_the_cheap_finding(self, monkeypatch, tmp_path):
        judge = _PlanJudge()
        out = _run(monkeypatch, tmp_path, _transcript(tmp_path, OFFER_ANSWER), judge, OFFER_ANSWER)

        assert judge.calls == 1
        assert out["decision"] == "block"
        assert "볼 수 있어요" in out["reason"] and "건수가 12건이다" in out["reason"]

    def test_one_state_file_counts_every_block_of_the_turn(self, monkeypatch, tmp_path):
        transcript = _transcript(tmp_path, OFFER_ANSWER)
        _run(monkeypatch, tmp_path, transcript, _PlanJudge(), OFFER_ANSWER)

        files = sorted(p.name for p in (tmp_path / "state").glob("finish-hook-*.json"))
        assert len(files) == 1 and files[0].endswith(".budget.json")
        state = json.loads((tmp_path / "state" / files[0]).read_text(encoding="utf-8"))
        assert state["spent"] == 1 and state["by_rule"] == {"offer": 1, "plan_check": 1}
        assert not list((tmp_path / "state").glob("finish-hook-*.count"))

    def test_budget_spent_releases_even_a_new_plan_finding(self, monkeypatch, tmp_path):
        transcript = _transcript(tmp_path, OFFER_ANSWER)
        env = ((fr.REWRITE_BUDGET_ENV, "1"),)
        first = _run(monkeypatch, tmp_path, transcript, _PlanJudge(), OFFER_ANSWER, env)
        second = _run(monkeypatch, tmp_path, transcript, _PlanJudge(), OFFER_ANSWER, env)

        assert first["decision"] == "block" and second == {}

    def test_log_mode_rule_is_written_to_the_record_not_the_reason(self, monkeypatch, tmp_path):
        transcript = _transcript(tmp_path, OFFER_ANSWER)
        env = ((finish_modes.RULE_MODES_ENV, "offer=log"),)
        out = _run(monkeypatch, tmp_path, transcript, _PlanJudge(), OFFER_ANSWER, env)

        assert "볼 수 있어요" not in out["reason"]
        lines = (tmp_path / "state" / "finish-hook-verify.jsonl").read_text(encoding="utf-8").splitlines()
        logged = [json.loads(x) for x in lines if "logged" in json.loads(x)]
        assert logged and logged[0]["logged"][0]["name"] == "offer"


@pytest.mark.parametrize("name", ["SCA_FINISH_REWRITE_BUDGET", "SCA_FINISH_RULE_MODES"])
def test_engine_env_lets_the_budget_and_mode_switches_through(name):
    from slack_cli_agent.engine.environment import ClaudeEnvironmentPolicy

    assert name in ClaudeEnvironmentPolicy.ADDITIONAL_ALLOWED_VARS
